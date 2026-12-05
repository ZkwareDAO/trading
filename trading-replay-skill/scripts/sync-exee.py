#!/usr/bin/env python3
"""sync-exee.py — 每日策略项目备份

从实盘机器同步策略项目快照到本地，按 snapshot/{day}/{策略文件夹}/ 存放。

用法:
     python3 sync-exee.py                       # 备份昨天（默认）
     python3 sync-exee.py --date 20260807       # 备份指定日期
     python3 sync-exee.py --config config.yaml  # 指定配置文件

流程:
  1. 读 config.yaml，遍历所有 model(product/paper/smoking) 下配置的策略
  2. rsync 拉取策略项目，排除 logs / .venv / backtest_output（.gitignore 产物）
     —— data 目录体积大，一并排除，仅按第 3 步拉取必要子集
  3. 额外同步 data 指定文件（day 默认昨天，格式 YYYYMMDD）:
       Python（目录名为 runtime 名，非 config key，故拉整目录）:
         data/signals/                         （整个目录，{runtime名}/{day}.csv）
         data/positions/                       （整个目录，{runtime名}.json）
         data/history_positions/               （整个目录，{runtime名}/{day}.csv）
       Rust（实盘落盘为 data/state/，Store 快照按日期分目录）:
         data/state/{day}/signal.csv           （信号）
         data/state/{day}/position.csv         （持仓表，deleted=1 为已平仓软删行）
         data/state/{day}/history_position.csv （平仓历史）
         data/state/{day}/stop.csv             （止损状态）
         data/state/{day}/cooldown.csv         （冷却状态）
         data/state/history_positions/         （整个目录，对外固定列报表 {runtime名}/{day}.csv）
     data 子集独立存放至 replay_data/{day}/{策略文件夹}/data/
  4. 代码存放至 snapshot/{day}/{策略文件夹}/，目录结构与远程一致
     （与 replay_outputs 对仗：replay_data=实盘输入基准，replay_outputs=回测结果）
  5. 同步完成后扫描所有快照，收集代币去重，生成 symbols.yaml（供 download_data.py 读取）

约定:
   - 策略文件夹 = config 中 path 的 basename
   - 策略名     = config 中的 key，同时作为 data 子目录的 strategy_id
   - host 字段可填 user@ip 或 ssh 别名；端口/密钥走 ~/.ssh/config
   - lang 字段: python（默认）| rust
"""

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import yaml

# 本地 host 标识：这些写法表示源就在本机，走本地拷贝而非 ssh
LOCAL_HOSTS = {"", "127.0.0.1", "localhost", "::1"}

# 同步时排除的目录：运行产物、虚拟环境、大数据目录
# data 整体排除：体积大，仅按需求第 3 步拉取必要子集。
# 以 "/" 锚定项目根目录（rsync 无锚定会匹配任意层级，曾误伤 crates/data 源码 crate）
EXCLUDE_DIRS = ["/logs", "/.venv", "/backtest_output", "/data"]

# config 顶层 model 分组
MODEL_KEYS = ["product", "paper", "smoking"]


def parse_day(value):
    """解析日期，默认昨天，校验 YYYYMMDD 格式"""
    if not value:
        value = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
    if len(value) != 8 or not value.isdigit():
        sys.exit(f"❌ 日期格式错误: {value}，应为 YYYYMMDD（如 20260807）")
    return value


def load_config(path):
    """加载 YAML 配置"""
    if not Path(path).is_file():
        sys.exit(f"❌ 配置文件不存在: {path}")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def detect_lang(project_path):
    """自动检测策略语言类型

    检测规则：
    - 存在 Cargo.toml → rust
    - 存在 requirements.txt 或 strategy_core/ → python
    - 默认 python（向后兼容）
    """
    p = Path(project_path)
    if (p / "Cargo.toml").is_file():
        return "rust"
    if (p / "requirements.txt").is_file() or (p / "strategy_core").is_dir():
        return "python"
    return "python"


def iter_strategies(config):
    """遍历所有 model 下的策略，yield (策略名, host, remote_path, lang, folder, state_path)

    lang 自动检测：config 中显式指定 lang 优先，否则通过 detect_lang() 自动判断。
    folder：代码快照目录名（本地），缺省取 path 的 basename；
            多策略共用同一仓库（一进程一策略）且未显式配 folder 时，
            自动拼 `{basename}_{config key}`，避免快照目录互相覆盖（与 replay.py 同口径）。
    state_path：运行状态根（远程，相对 path 或绝对），缺省 data/state；
            一进程一策略、各自 --output-dir 时指向 data/{strat}/state。
    """
    entries = []
    for model in MODEL_KEYS:
        strategies = config.get(model) or {}
        if not isinstance(strategies, dict):
            continue
        for name, cfg in strategies.items():
            if isinstance(cfg, dict) and cfg.get("path"):
                entries.append((name, cfg))

    base_counts = {}
    for name, cfg in entries:
        base = Path(str(cfg["path"])).name or name
        base_counts[base] = base_counts.get(base, 0) + 1

    for name, cfg in entries:
        base = Path(str(cfg["path"])).name or name
        default_folder = f"{base}_{name}" if base_counts[base] > 1 else base
        folder = cfg.get("folder") or default_folder
        lang = cfg.get("lang") or detect_lang(cfg["path"])
        yield (name, cfg.get("host", ""), cfg["path"], lang, folder,
               cfg.get("state_path"))


def collect_symbols(snapshot_base, config=None):
    """扫描所有快照，收集代币/品种去重

    支持两种模板：
    - Python: strategies/*/overrides/*.yaml 文件名即代币
    - Rust: config/{strategy}/strategy.yaml 的 universe，或旧版 symbols 列表

    注意（重要）：
    - 收集**全部** universe 品种，不按币种/交易所过滤。加密、商品期货
      （CU/I/RB 等）都要保留，后续可能有非 Binance 的数据源/回测管线消费。
    - 同时记录每个符号声明的 exchange（写入 symbols.yaml 的 exchanges 段），
      由具体下载器决定自己能处理哪些，而不是在收集阶段丢弃。
    - **不按“当日实盘策略族”过滤**：只要策略配置存在，即使当天没仓位/没信号，
      也要把它的 universe 纳入，否则空仓策略会缺数据、无法回放。

    返回 (sorted_symbols, {SYMBOL: EXCHANGE})。
    跳过 .tmp-* 临时目录。
    """
    symbols = set()
    exchanges = {}

    def add(sym, ex=None):
        if not isinstance(sym, str) or not sym.strip():
            return
        s = sym.strip().upper()
        symbols.add(s)
        if isinstance(ex, str) and ex.strip() and s not in exchanges:
            exchanges[s] = ex.strip().upper()

    if not snapshot_base.is_dir():
        return [], {}
    for folder_dir in snapshot_base.iterdir():
        if not folder_dir.is_dir() or folder_dir.name.startswith(".tmp-"):
            continue

        # Python 模式：strategies/*/overrides/*.yaml
        strategies_dir = folder_dir / "strategies"
        if strategies_dir.is_dir():
            for strat_dir in strategies_dir.iterdir():
                if not strat_dir.is_dir():
                    continue
                overrides_dir = strat_dir / "overrides"
                if not overrides_dir.is_dir():
                    continue
                for f in overrides_dir.glob("*.yaml"):
                    if f.is_file() and not f.name.startswith("."):
                        add(f.stem)

        # Rust 模式：config/{strategy}/strategy.yaml（universe）或旧版 symbols
        config_dir = folder_dir / "config"
        if config_dir.is_dir():
            # 配置文件名而非代币：新版横截面用 strategy.yaml + universe，
            # 旧版单文件可能有 example/contracts 等，均不可当 symbol。
            reserved_stems = {"STRATEGY", "EXAMPLE", "CONTRACTS", "CONFIG", "GLOBAL"}
            for yaml_file in config_dir.rglob("*.yaml"):
                if yaml_file.name.startswith("_"):
                    continue  # 跳过 _global
                try:
                    strat_cfg = yaml.safe_load(yaml_file.read_text(encoding="utf-8")) or {}
                except Exception:
                    continue
                if not isinstance(strat_cfg, dict):
                    continue
                # {SYMBOL}.yaml 文件名模式：stem 即代币（如 BTCUSDT.yaml / CU.yaml）
                if yaml_file.parent != config_dir:
                    stem = yaml_file.stem.upper()
                    if (stem not in reserved_stems
                            and not stem.startswith(".")
                            and "strategy_type" not in strat_cfg):
                        add(stem)
                # 新版横截面：universe 列表（[{symbol: BTCUSDT, exchange: binance}, ...] 或字符串）
                for item in strat_cfg.get("universe", []) or []:
                    if isinstance(item, dict):
                        add(item.get("symbol"), item.get("exchange"))
                    else:
                        add(item)
                for sym in strat_cfg.get("symbols", []):
                    if isinstance(sym, dict):
                        add(sym.get("symbol"), sym.get("exchange"))
                    else:
                        add(sym)
                # 单文件模式
                if "symbol" in strat_cfg:
                    add(strat_cfg["symbol"], strat_cfg.get("exchange"))

    # 单文件模式兜底：仍无代币时，扫源项目 data/klines/1m/{SYMBOL}_1m.csv
    # （模板单文件配置无 symbols 字段，代币隐含在本地 K线文件名中；
    #   远程 host 无法直接扫，留待 replay 阶段兜底）
    if not symbols and config:
        for _name, host, remote_path, _lang, _folder, _state in iter_strategies(config):
            if not is_local(host):
                continue
            klines_dir = Path(remote_path) / "data" / "klines" / "1m"
            if not klines_dir.is_dir():
                continue
            for f in klines_dir.glob("*_1m.csv"):
                add(f.name.replace("_1m.csv", ""))

    return sorted(symbols), exchanges


def write_symbols_yaml(symbols, path, exchanges=None):
    """写 symbols.yaml（供 download_data.py 等下游读取）

    格式:
        symbols:
          - BTCUSDT
          - CU
        exchanges:      # 可选，声明该符号所属交易所
          CU: SHFE
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# 自动生成 — 由 sync-exee.py 从快照收集去重，勿手改\n")
        f.write("# 供 download_data.py 读取；exchanges 段供下载器选择数据源\n")
        f.write("symbols:\n")
        for sym in symbols:
            f.write(f"  - {sym}\n")
        if exchanges:
            f.write("exchanges:\n")
            for sym in symbols:
                if sym in exchanges:
                    f.write(f"  {sym}: {exchanges[sym]}\n")


def run(cmd):
    """执行命令，实时输出，返回是否成功"""
    print(f"  $ {' '.join(cmd)}")
    return subprocess.run(cmd).returncode == 0


def is_local(host):
    """源是否在本机：空 / 127.0.0.1 / localhost / ::1 视为本地"""
    return (host or "").strip() in LOCAL_HOSTS


def resolve_workspace(config):
    """统一工作区：config.workspace → REPLAY_WORKSPACE → 当前目录。"""
    raw = str(config.get("workspace") or "").strip()
    if not raw:
        raw = os.environ.get("REPLAY_WORKSPACE", "").strip()
    return Path(raw).expanduser().resolve() if raw else Path.cwd().resolve()


def local_source_roots(config):
    """本机策略源根目录；远端 host 不参与本地写保护。"""
    roots = []
    for _name, host, remote_path, _lang, _folder, _state in iter_strategies(config):
        if is_local(host) and remote_path:
            roots.append(Path(str(remote_path)).expanduser().resolve())
    return roots


def ensure_not_under_sources(path, label, roots):
    """写目标不得落在任何本机策略源目录内（防止 rsync --delete 误伤实盘仓库）。"""
    real = Path(path).expanduser().resolve()
    for root in roots:
        if real == root or root in real.parents:
            sys.exit(f"❌ {label} 位于策略源目录内，拒绝写入: {real} (source={root})")
    return real


def rsync_pull(host, remote, local, excludes=None):
    """rsync 拉取 remote → local，排除指定目录

    本地 host（127.0.0.1 等）走纯本地 rsync（无 -e ssh）；
    远程 host 走 rsync over ssh。
    """
    if is_local(host):
        src = f"{remote}/"
    else:
        src = f"{host}:{remote}/"
    cmd = ["rsync", "-az", "--delete"]
    if not is_local(host):
        cmd += ["-e", "ssh -o StrictHostKeyChecking=accept-new"]
    for d in excludes or []:
        cmd += ["--exclude", f"{d}/"]
    cmd += [src, f"{local}/"]
    return run(cmd)


def sync_data_files(host, remote_path, local_dir, day, name, lang="python", state_path=None):
    """同步 data 指定子集

    Python 模板（拉整目录：目录名为 runtime 名如 DOLPHINV2_4H_2_BTCUSDT_LIVE，
    与 config key 可能不同，拼路径会拉空）：
     - data/signals/               （整个目录）
     - data/positions/             （整个目录，{runtime名}.json）
     - data/history_positions/     （整个目录）

    Rust 模板（实盘落盘在 data/state/，非 data/store/）：
     - data/state/{day}/signal.csv           （信号）
     - data/state/{day}/position.csv         （持仓表，deleted=1 为已平仓软删行，读取需过滤）
     - data/state/{day}/history_position.csv （平仓历史）
     - data/state/{day}/stop.csv             （止损状态）
     - data/state/{day}/cooldown.csv         （冷却状态）
     - data/state/{day}/strategy_portfolio.csv（组合账本，进程在跑即登记，用于识别在跑策略）
     - data/state/history_positions/         （整个目录，对外固定列报表）

    单个 csv 缺失不算错（部分策略当天无信号/历史持仓）；
    --ignore-missing-args 让缺失文件不污染退出码。

    本地 host 走纯本地 rsync（无 ssh）。
    """
    prefix = "" if is_local(host) else f"{host}:"
    # 状态根：state_path 可配（相对 remote_path 或绝对）；缺省约定 data/state。
    # 一进程一策略各自 --output-dir data/{strat} 时传 data/{strat}/state。
    sp = (state_path or "").strip()
    if sp.startswith("/"):
        state_abs = sp.rstrip("/")            # 绝对：直连远端路径
        state_rel = None
    else:
        state_rel = (sp or "data/state").strip("/")
        state_abs = None

    def remote_state(sub: str) -> str:
        """拼远端状态子路径（sub 如 '{day}/signal.csv' 或 'history_positions'）。"""
        if state_abs is not None:
            return f"{state_abs}/{sub}"
        return f"{remote_path}/{state_rel}/{sub}"

    if lang == "rust":
        remote_files = [
            (f"{day}/signal.csv", f"{day}/signal.csv"),
            (f"{day}/position.csv", f"{day}/position.csv"),
            (f"{day}/history_position.csv", f"{day}/history_position.csv"),
            (f"{day}/stop.csv", f"{day}/stop.csv"),
            (f"{day}/cooldown.csv", f"{day}/cooldown.csv"),
            (f"{day}/strategy_portfolio.csv", f"{day}/strategy_portfolio.csv"),
            ("history_positions", "history_positions"),
        ]
    else:
        remote_files = [
            ("data/signals", "data/signals"),
            ("data/positions", "data/positions"),
            ("data/history_positions", "data/history_positions"),
        ]
    ok = True
    for remote_sub, local_sub in remote_files:
        # 本地落盘统一为 data/state/**（Rust）或 data/**（Python），
        # 与远端 state_path 指定无关，下游布局保持稳定。
        if lang == "rust":
            # 统一取父目录：单文件落到 state/{day}/，目录（history_positions）
            # 落到 state/ 下，由 rsync 自行创建同名子目录，避免多嵌一层。
            local_target = (local_dir / "data" / "state" / local_sub).parent
        else:
            local_target = local_dir / Path(local_sub).parent
        local_target.mkdir(parents=True, exist_ok=True)
        cmd = ["rsync", "-az", "--ignore-missing-args"]
        if not is_local(host):
            cmd += ["-e", "ssh -o StrictHostKeyChecking=accept-new"]
        src = remote_state(remote_sub) if lang == "rust" else f"{remote_path}/{remote_sub}"
        cmd += [f"{prefix}{src}", f"{local_target}/"]
        print(f"  $ {' '.join(cmd)}")
        r = subprocess.run(cmd)
        # positions 等目录，缺失才告警；单日 csv 缺失可接受
        if r.returncode != 0 and not remote_sub.endswith(".csv"):
            ok = False
    return ok


def main():
    ap = argparse.ArgumentParser(description="每日策略项目备份")
    ap.add_argument("--date", default=None, help="备份日期 YYYYMMDD，默认昨天")
    ap.add_argument("--config", default="config.yaml", help="配置文件路径")
    ap.add_argument("--snapshot-dir", default=None,
                    help="快照根目录（默认 <workspace>/snapshot）")
    ap.add_argument("--data-dir", default=None,
                    help="data 子集根目录（默认 <workspace>/replay_data）")
    args = ap.parse_args()

    day = parse_day(args.date)
    config = load_config(args.config)

    # 统一工作区：config.workspace → REPLAY_WORKSPACE → cwd；写目标不得落入策略源目录。
    workspace = resolve_workspace(config)
    source_roots = local_source_roots(config)
    ensure_not_under_sources(workspace, "workspace", source_roots)

    def resolve_path(value, default_rel):
        if value:
            p = Path(value).expanduser()
            if p.is_absolute():
                return p.resolve()
            return (workspace / p).resolve()
        return (workspace / default_rel).resolve()

    print(f"  工作区(workspace): {workspace}")

    snapshot_base = resolve_path(args.snapshot_dir, "snapshot") / day
    ensure_not_under_sources(snapshot_base, "快照输出目录", source_roots)
    snapshot_base.mkdir(parents=True, exist_ok=True)
    data_base = resolve_path(args.data_dir, "replay_data") / day
    ensure_not_under_sources(data_base, "replay_data 输出目录", source_roots)
    data_base.mkdir(parents=True, exist_ok=True)

    print(f"=== sync-exee 开始，日期 {day} ===")

    seen_data = set()          # 已占用的 replay_data 目录（一仓库多策略时按配置名另立）
    done_paths = set()         # 已同步过的代码源（同一仓库多策略共享快照）
    success, fail = 0, 0
    for name, host, remote_path, lang, folder, state_path in iter_strategies(config):
        local_dir = snapshot_base / folder
        data_folder = folder

        print(f"\n--- {name} → snapshot/{day}/{folder}/ ---")
        print(f"  源: {host or '(本地)'}:{remote_path} [lang={lang}]"
              f"{' state=' + state_path if state_path else ''}")
        if not host:
            print(f"  ⚠ {name}: 缺少 host，跳过")
            fail += 1
            continue

        # 同一仓库（path）多策略：代码快照只拉一次，后续策略复用
        if remote_path in done_paths and local_dir.is_dir():
            print(f"  代码快照已存在，复用（同仓库多策略）")
        else:
            # 临时目录，成功后原子移动到最终位置
            tmp_dir = snapshot_base / f".tmp-{folder}"
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
            tmp_dir.mkdir(parents=True, exist_ok=True)

            # 步骤 2: 拉取代码（排除产物/venv/data；Rust 排除 target/）
            excludes = list(EXCLUDE_DIRS)
            if lang == "rust" and "target" not in excludes:
                excludes.append("target")
            if not rsync_pull(host, remote_path, tmp_dir, excludes=excludes):
                print(f"  ❌ {name}: 代码同步失败")
                shutil.rmtree(tmp_dir, ignore_errors=True)
                fail += 1
                continue

            # 原子移动到最终位置
            if local_dir.exists():
                shutil.rmtree(local_dir)
            tmp_dir.rename(local_dir)
            done_paths.add(remote_path)
            print(f"  ✅ {name}: 已备份到 snapshot/{day}/{folder}/")

        # 数据目录去重：同 folder 下多条策略各自有自己的 state（一进程一策略）时，
        # 落 replay_data/{day}/{folder}（首条）/ {配置名}（后续），避免互相覆盖。
        if data_folder in seen_data:
            data_folder = name
        seen_data.add(data_folder)

        # 步骤 3: 拉取 data 指定子集 → replay_data/{day}/{data_folder}/data/
        data_dir = data_base / data_folder
        sync_data_files(host, remote_path, data_dir, day, name, lang=lang,
                        state_path=state_path)
        success += 1

    # 步骤 5: 扫描快照收集代币去重 → 生成 symbols.yaml
    symbols, exchanges = collect_symbols(snapshot_base, config=config)
    symbols_path = snapshot_base / "symbols.yaml"
    write_symbols_yaml(symbols, symbols_path, exchanges=exchanges)
    print(f"\n✅ 生成 {symbols_path}（{len(symbols)} 个代币，已去重）")

    print(f"\n=== 完成: {success} 成功, {fail} 失败 ===")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
