#!/usr/bin/env python3
"""replay.py — 每日回放回测

遍历本地快照，对每个策略执行回测，结果输出到 replay_outputs/{day}/。

用法:
     python3 replay.py                        # 回放昨天（默认）
     python3 replay.py --date 20260807        # 回放指定日期快照
     python3 replay.py --start 20260801 --end 20260807  # 自定义回测区间

流程:
  1. 读 config.yaml
  2. replay 日期默认昨天，可 --date 指定
  3. 遍历 config 策略名，cd 到 snapshot/{day}/{策略文件夹}/
  4. Python: 创建 venv + 执行 scripts/run_backtest_batch.sh
     Rust: cargo build --release + cargo run -- backtest
  5. 回测结果输出到 replay_outputs/{day}/{策略文件夹}/

约定:
  - 策略文件夹 = config 中 path 的 basename
  - lang 字段决定回测方式（python 默认，rust 可选）
"""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import yaml
from typing import Optional

# 实盘 runtime 名 → 策略族名：sa_1m_3_BTCUSDT_LIVE → sa（去掉 mode 后缀、周期-杠杆段与代币段）
MODE_SUFFIX_RE = re.compile(r"_(LIVE|PAPER(?:_TRADING)?|SMOKING|BACKTEST|PROD|PRODUCTION)$", re.I)
TIMEFRAME_RE = re.compile(r"(?:_\d+[A-Za-z]+_\d+)+$")
QUOTE_SUFFIXES = ("FDUSD", "BUSD", "USDT", "USDC", "TUSD", "USD")
STRATEGY_NAME_RE = re.compile(r'\\?"strategy_name\\?"\\s*:\\s*\\?"([^"\\\\]+)')


def family_of_runtime(runtime: str) -> str:
    """runtime → 策略族名：依次去 mode 后缀、尾部代币段、周期-杠杆段。

    顺序必须「先代币、后周期」：代币段总在末尾，周期段(_1m_3)在代币前。
    """
    name = (runtime or "").strip()
    name = MODE_SUFFIX_RE.sub("", name)
    parts = name.split("_")
    if len(parts) > 1 and parts[-1].upper().endswith(QUOTE_SUFFIXES) and len(parts[-1]) >= 5:
        name = "_".join(parts[:-1])
    name = TIMEFRAME_RE.sub("", name)
    return name

# config 顶层 model 分组
MODEL_KEYS = ["product", "paper", "smoking"]

# 回测数据目录（= download_data.py 的 K线写入路径，与 settings.csv_dir 一致）
BACKTEST_DATA_DIR = "./data/klines"

# 视为“本机”的 host 写法（这些策略源目录纳入写保护）
LOCAL_HOSTS = {"", "127.0.0.1", "localhost", "::1"}


def is_local_host(host):
    return (host or "").strip() in LOCAL_HOSTS


def resolve_workspace(config):
    """统一工作区解析：config.workspace → REPLAY_WORKSPACE → 当前目录。"""
    raw = str(config.get("workspace") or "").strip()
    if not raw:
        raw = os.environ.get("REPLAY_WORKSPACE", "").strip()
    return Path(raw).expanduser().resolve() if raw else Path.cwd().resolve()


def local_source_roots(config):
    """本机策略源根目录；远端 host 不参与本地写保护。"""
    roots = []
    for model in MODEL_KEYS:
        strategies = config.get(model) or {}
        if not isinstance(strategies, dict):
            continue
        for _name, cfg in strategies.items():
            if not isinstance(cfg, dict) or not cfg.get("path"):
                continue
            if not is_local_host(cfg.get("host", "")):
                continue
            roots.append(Path(str(cfg["path"])).expanduser().resolve())
    return roots


def ensure_not_under_sources(path, label, roots):
    """写目标不得落在任何本机策略源目录内（防止回写实盘仓库）。"""
    real = Path(path).expanduser().resolve()
    for root in roots:
        if real == root or root in real.parents:
            sys.exit(f"❌ {label} 位于策略源目录内，拒绝写入: {real} (source={root})")
    return real


def derive_entry_data_dir(remote_path, state_path, entry_data_dir=None):
    """推导某进程自己的 K 线根目录（约定：<path>/data/klines_<account>）。

    优先级：entry 级 data_dir > 按 state_path 段推导 > None（调用方回退全局）。
    例：state_path=data/live_<account>/state → <path>/data/klines_<account>。
    """
    if entry_data_dir:
        return Path(str(entry_data_dir)).expanduser()
    if not remote_path:
        return None
    data_root = Path(str(remote_path)).expanduser() / "data"
    prefixes = re.compile(r"^(live|prod|paper|smoking|smoke)[_-]", re.I)
    for part in Path(str(state_path or "")).parts:
        for token in (part, prefixes.sub("", part)):
            if not token:
                continue
            candidate = data_root / f"klines_{token}"
            try:
                if candidate.is_dir():
                    return candidate.resolve()
            except OSError:
                continue
    return None


def ensure_data_dir_safe(path, label, workspace, roots, allow_external=False):
    """K 线目录校验。

    - 位于本机策略源目录：仅允许**纯嵌套**（无扁平 legacy 文件），因为引擎读到
      扁平文件会 rename 写回源目录；有扁平文件直接拒绝。
    - 其余目录：默认必须在 workspace 内（allow_external 可放宽）。
    """
    real = Path(path).expanduser().resolve()
    forbidden = [r for r in roots if real == r or r in real.parents]
    if forbidden:
        flat = list((real / "1m").glob("*_1m.csv")) if (real / "1m").is_dir() else []
        if flat:
            sys.exit(f"❌ {label} 位于策略源目录且含扁平 K 线，回测会 rename 写入实盘: "
                     f"{real}（共 {len(flat)} 个，如 {flat[0].name}）")
        return real
    return ensure_in_workspace(real, label, workspace, allow_external=allow_external)


def ensure_in_workspace(path, label, workspace, allow_external=False):
    """K 线等可写目录必须位于 workspace 内（软链会因 realpath 被识别）。"""
    real = Path(path).expanduser().resolve()
    ws = Path(workspace).resolve()
    if not allow_external and real != ws and ws not in real.parents:
        sys.exit(f"❌ {label} 必须位于 workspace 内: {real} (workspace={ws})；"
                 "如确需外部目录请加 --allow-external-data-dir，"
                 "或在 config.yaml 设 allow_external_data_dir: true")
    return real


def parse_day(value):
    """解析日期，默认昨天，校验 YYYYMMDD 格式"""
    if not value:
        value = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
    if len(value) != 8 or not value.isdigit():
        sys.exit(f"❌ 日期格式错误: {value}，应为 YYYYMMDD")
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
    """遍历所有 model 下的策略，yield (策略名, 策略文件夹, lang, state_path, host)

    lang 自动检测：config 中显式指定 lang 优先，否则通过 detect_lang() 自动判断。
    folder：代码快照目录名，缺省 path 的 basename；与 sync-exee.py 同口径。
            多个策略共用同一仓库（一进程一策略）且未显式配 folder 时，
            自动拼 `{basename}_{config key}` 避免快照目录互相覆盖。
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
        yield (name, folder, lang, cfg.get("state_path"), cfg.get("host", ""),
               cfg.get("data_dir"), cfg["path"])


def ensure_venv(proj_dir):
    """在快照目录内创建 .venv（已存在则复用），返回 venv 的 python 路径"""
    proj_dir = Path(proj_dir).resolve()
    venv_dir = proj_dir / ".venv"
    python = venv_dir / "bin" / "python"
    if not python.is_file():
        r = subprocess.run(["python3", "-m", "venv", str(venv_dir)],
                           cwd=str(proj_dir))
        if r.returncode != 0:
            return None

    req = proj_dir / "requirements.txt"
    if req.is_file():
        subprocess.run([str(python), "-m", "pip", "install", "-q", "-r", str(req)],
                       cwd=str(proj_dir))
    return str(python)


def with_venv_env(venv_python):
    """构造激活了 venv 的环境变量（PATH 前置 venv/bin）"""
    env = os.environ.copy()
    venv_bin = str(Path(venv_python).parent)
    env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
    env["VIRTUAL_ENV"] = str(Path(venv_python).parent.parent)
    return env


def collect_strategy_symbols(proj_dir):
    """扫描 Python 快照内策略与代币，返回 (strategies, symbols)

    遍历 proj_dir/strategies/*/ 子目录，扫 overrides/*.yaml 文件名收集代币。
    """
    strategies_dir = proj_dir / "strategies"
    strat_names = []
    sym_set = set()
    sym_list = []
    if not strategies_dir.is_dir():
        return [], []
    for sub in strategies_dir.iterdir():
        if not sub.is_dir() or sub.name.startswith("__") or sub.name.startswith("."):
            continue
        overrides_dir = sub / "overrides"
        if not overrides_dir.is_dir():
            continue
        has_sym = False
        for f in overrides_dir.glob("*.yaml"):
            if f.is_file() and not f.name.startswith("."):
                sym = f.stem.upper()
                if sym not in sym_set:
                    sym_set.add(sym)
                    sym_list.append(sym)
                has_sym = True
        if has_sym:
            strat_names.append(sub.name)
    return strat_names, sym_list


def family_of_strategy_id(strategy_id):
    """组合账本 strategy_id → 策略族名（new_dolphin:main → new_dolphin）。"""
    return (str(strategy_id or "").split(":", 1)[0]).strip().lower()


def collect_live_portfolio_families(replay_data_day):
    """从 state/{day}/strategy_portfolio.csv 提取“当日确实在运行”的策略族。

    组合账本是策略实例注册表：一进程一策略，只要在跑就必有一行（与是否下单无关），
    能覆盖“零仓位零信号”的新上线策略，而这正是实盘留痕表（history_positions /
    signal.csv）天然缺失的那类。liquidating 视为仍在收口，也纳入。
    返回小写集合；文件缺失或坏行时返回空集合。
    """
    families = set()
    if not replay_data_day.is_dir():
        return families
    for proj in sorted(p for p in replay_data_day.iterdir() if p.is_dir()):
        path = proj / "data" / "state" / replay_data_day.name / "strategy_portfolio.csv"
        if not path.is_file():
            continue
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
        except (OSError, csv.Error):
            continue
        for row in rows:
            if str(row.get("deleted", "0")) != "0":
                continue
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if str(payload.get("phase") or "").lower() not in ("running", "liquidating"):
                continue
            fam = family_of_strategy_id(payload.get("strategy_id"))
            if fam:
                families.add(fam)
    return families


def collect_live_families(replay_data_day):
    """从实盘快照数据里提取当日策略族名（sa_1m_3_BTCUSDT_LIVE → sa）。

    三个来源合并（小写集合）：
    - history_positions 的 runtime 目录名（有平仓记录才会生成）；
    - state/{day}/*.csv 的 strategy_name 字段（有信号/仓位才落盘）；
    - state/{day}/strategy_portfolio.csv 的 strategy_id（进程在跑即登记）。
    无数据时返回空集合（调用方回落为不过滤）。
    """
    families = collect_live_portfolio_families(replay_data_day)
    if not replay_data_day.is_dir():
        return families
    for proj in sorted(p for p in replay_data_day.iterdir() if p.is_dir()):
        state_root = proj / "data" / "state"
        hist_root = state_root / "history_positions"
        names = []
        if hist_root.is_dir():
            names += [p.name for p in hist_root.iterdir() if p.is_dir()]
        day_dir = state_root / replay_data_day.name
        if day_dir.is_dir():
            for f in sorted(day_dir.glob("*.csv")):
                try:
                    with open(f, "r", encoding="utf-8-sig", newline="") as fh:
                        for row in csv.DictReader(fh):
                            raw = row.get("payload_json") or ""
                            m = STRATEGY_NAME_RE.search(raw)
                            if m:
                                names.append(m.group(1))
                except (OSError, csv.Error):
                    continue
        for n in names:
            fam = family_of_runtime(n)
            if fam:
                families.add(fam.lower())
    return families


def preferred_group_from_state(proj_dir, state_path):
    """state_path 中与 config/<group>/ 目录同名的段 → 优先回测该组配置。

    不依赖固定命名：只要 state_path 里出现与配置组同名的段，
    就认为该组是当前进程的实盘配置，避免同仓扁平基线抢跑。
    """
    config_dir = Path(proj_dir) / "config"
    if not config_dir.is_dir():
        return None
    groups = {p.name for p in config_dir.iterdir() if p.is_dir()}
    for part in Path(str(state_path or "")).parts:
        if part in groups:
            return part
    return None


def collect_symbols_rust(proj_dir, klines_dir=None, preferred_group=None):
    """扫描 Rust 快照配置，返回 (strategies, symbols, families)

    兼容三种配置形态：
    - 两层配置集：config/<group>/<strategy>/strategy.yaml（新版实盘，一进程一策略）
    - 一层策略：config/<strategy>/strategy.yaml（strategy_type + universe）
    - 旧版：config/<strategy>/example.yaml 或 {SYMBOL}.yaml

    strategies 为 config 下相对标识：两层为 `group/strategy`，一层为 `strategy`；
    回测以 --config config/<id>/strategy.yaml 调用。
    families: {strategy_id: 族名}（strategy_id 段或 strategy_type），供运行族过滤。
    preferred_group: 快照内同时存在同名扁平配置时（如 config/<strategy>/），
    优先只返回 state_path 对应 group 下的候选，避免用错基线。
    """
    config_dir = proj_dir / "config"
    if not config_dir.is_dir():
        return [], [], {}

    def load_cfg(yaml_file):
        try:
            cfg = yaml.safe_load(yaml_file.read_text(encoding="utf-8")) or {}
        except Exception:
            return None
        return cfg if isinstance(cfg, dict) else None

    def family_of(cfg, fallback):
        sid = str((cfg or {}).get("strategy_id") or "").strip()
        if sid:
            return sid.split(":", 1)[0].strip().lower()
        st = str((cfg or {}).get("strategy_type") or "").strip()
        return (st or fallback).lower()

    def scan_strategy_dir(sdir, strat_id, group):
        """扫描一个策略目录，返回 (strat_id, group, family, syms, is_crosssec) 或 None。"""
        syms, usable, is_crosssec, family = [], False, False, None
        for yaml_file in sorted(sdir.glob("*.yaml")):
            if yaml_file.name.startswith("_"):
                continue
            cfg = load_cfg(yaml_file)
            if cfg is None:
                continue
            # 新版横截面配置：strategy_type + universe（--config 取该文件）
            if cfg.get("strategy_type"):
                is_crosssec = True
                usable = True
                family = family_of(cfg, sdir.name)
                for item in cfg.get("universe", []) or []:
                    s = item.get("symbol") if isinstance(item, dict) else item
                    if isinstance(s, str) and s.strip().upper() not in syms:
                        syms.append(s.strip().upper())
                continue
            # 旧版：{SYMBOL}.yaml 文件名即代币
            stem = yaml_file.stem.upper()
            if stem != "EXAMPLE" and not stem.startswith("."):
                usable = True
                if stem not in syms:
                    syms.append(stem)
            for sym in cfg.get("symbols", []) or []:
                s = sym.get("symbol") if isinstance(sym, dict) else sym
                if isinstance(s, str) and s.strip().upper() not in syms:
                    syms.append(s.strip().upper())
        if not usable:
            return None
        return (strat_id, group, family or family_of({}, sdir.name), syms, is_crosssec)

    candidates = []
    for sub in sorted(config_dir.iterdir()):
        if not sub.is_dir() or sub.name.startswith(("_", ".")):
            continue
        direct_yamls = [y for y in sorted(sub.glob("*.yaml"))
                        if not y.name.startswith("_")]
        # 本身含 strategy_type → 一层策略目录；否则目录里直接是 {SYMBOL}.yaml（旧版）
        is_single = any((load_cfg(y) or {}).get("strategy_type") for y in direct_yamls)
        if not is_single and direct_yamls:
            is_single = any(y.stem.upper() not in {"EXAMPLE", "CONTRACTS"}
                            for y in direct_yamls)
        if is_single:
            cand = scan_strategy_dir(sub, sub.name, None)
            if cand:
                candidates.append(cand)
            continue
        # 两层配置集：group/<strategy>/strategy.yaml
        for sdir in sorted(sub.iterdir()):
            if not sdir.is_dir() or sdir.name.startswith(("_", ".")):
                continue
            cand = scan_strategy_dir(sdir, f"{sub.name}/{sdir.name}", sub.name)
            if cand:
                candidates.append(cand)

    # 优先可回测的横截面配置；example_* 目录视为模板跳过。
    def is_example(c):
        return c[0].split("/")[-1].lower().startswith("example_")

    selected = [c for c in candidates if c[4] and not is_example(c)]
    if not selected:
        selected = [c for c in candidates if not is_example(c)] or candidates
    if preferred_group:
        preferred = [c for c in selected if c[1] == preferred_group]
        if preferred:
            selected = preferred

    strat_names = []
    families = {}
    sym_set = set()
    sym_list = []
    for strat_id, _group, family, syms, _flag in selected:
        if strat_id not in strat_names:
            strat_names.append(strat_id)
            families[strat_id] = family
        for s in syms:
            if s not in sym_set:
                sym_set.add(s)
                sym_list.append(s)

    # 单文件模式兜底：仍无代币时，从工作区 K线目录推断可用代币
    # （模板单文件配置无 symbols 字段，代币隐含在 data/klines/1m/{SYMBOL}_1m.csv 文件名中；
    #   快照不含 data/，读 replay 工作区根的 K线目录）
    if not sym_list:
        fallback_dirs = [proj_dir / "data" / "klines" / "1m",
                         Path.cwd() / "data" / "klines" / "1m"]
        if klines_dir:
            fallback_dirs.insert(0, Path(klines_dir).expanduser().resolve() / "1m")
        for kd in fallback_dirs:
            if not kd.is_dir():
                continue
            for f in sorted(kd.glob("*_1m.csv")):
                s = f.name.replace("_1m.csv", "").upper()
                if s and s not in sym_set:
                    sym_set.add(s)
                    sym_list.append(s)
            if sym_list:
                break

    return strat_names, sym_list, families


def ensure_klines_link(proj_dir, klines_dir):
    """把工作区 K 线目录软链到快照 data/klines

    快照由 sync-exee.py 生成时排除了 /data，Python 回测却在快照目录内以
    ./data/klines 读取 K 线，且 profile.data_dir 必须与 settings.csv_dir
    字符串一致（不能直接改成绝对路径），故用软链注入。
    """
    src = Path(klines_dir).expanduser().resolve()
    link = Path(proj_dir) / "data" / "klines"
    if link.is_symlink():
        if link.resolve() == src:
            return
        link.unlink()
    elif link.exists():
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(src, target_is_directory=True)


def ensure_backtest_profile(proj_dir, start, end, out_dir, template_path=None):
    """在快照 config/ 下生成 backtest.yaml（run-profile），返回生成路径

    动态写入 start/end/data_dir/output_dir，其余键取模板默认值。
    """
    config_dir = proj_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    profile_path = config_dir / "backtest.yaml"

    defaults = {}
    if template_path:
        tpl = Path(template_path)
    else:
        # 兼容两种布局：scripts/ 内（旧）与 templates/ 内（当前）
        tpl = Path(__file__).parent / "backtest.example.yaml"
        if not tpl.is_file():
            tpl = Path(__file__).parent.parent / "templates" / "backtest.example.yaml"
    if tpl.is_file():
        defaults = yaml.safe_load(tpl.read_text(encoding="utf-8")) or {}

    if profile_path.is_file():
        shutil.copy2(profile_path, config_dir / "backtest.yaml.bak")

    out_dir_abs = str(Path(out_dir).resolve())
    lines = [
        "# 由 replay.py 自动生成 — 勿手改",
        "# 回测 run-profile，承载运行方式（时间范围/资金/费率/输出/并发）。",
        "# start/end/data_dir/output_dir 由 replay 动态写入，覆盖模板默认值。",
        "",
        f"start: \"{start}\"",
        f"end: \"{end}\"",
        "",
        "# 资金与费用",
        f"cash: {defaults.get('cash', 5000)}",
        f"commission: {defaults.get('commission', 0.0004)}",
        "",
        "# 数据与输出（data_dir 与 settings.csv_dir 一致；output_dir 由 replay 指定）",
        f"data_dir: \"{BACKTEST_DATA_DIR}\"",
        f"output_dir: \"{out_dir_abs}\"",
        f"use_today_as_output_date: {str(defaults.get('use_today_as_output_date', True)).lower()}",
        f"log_level: \"{defaults.get('log_level', 'INFO')}\"",
        "",
        "# 并发",
        f"max_workers: {defaults.get('max_workers', 4)}",
        "",
    ]
    profile_path.write_text("\n".join(lines), encoding="utf-8")
    return profile_path


def read_warmup_days_rust(proj_dir, strat_name):
    """读取 Rust 策略配置的 warmup_days（缺省 30，与引擎默认一致）

    供回测 start 前推：单日回放窗口会因指标预热不足而无信号，
    start 需前推 warmup 天数（end 保持回放日不变）。
    兼容横截面 config/{dir}/strategy.yaml 与旧版 example.yaml/{SYMBOL}.yaml。
    """
    for name in ("strategy.yaml", "example.yaml",
                 f"{Path(strat_name).name}.yaml", "_global.yaml"):
        p = Path(proj_dir) / "config" / strat_name / name
        if not p.is_file():
            continue
        try:
            config = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        try:
            val = config.get("warmup_days")
            return max(0, int(val)) if val is not None else 30
        except (TypeError, ValueError):
            return 0
    return 30


def find_engine_binary(proj_dir) -> Optional[Path]:
    """在 target/release/ 里找回测二进制（仓内可能多个 [[bin]]，cargo run 无法自动选择）。

    优先名字含 strategy 的可执行文件；target/release/*.d 每个对应一个已构建 crate 目标。
    """
    release = Path(proj_dir) / "target" / "release"
    if not release.is_dir():
        return None
    cands = [p for p in release.glob("*.d") if not p.name.startswith("lib")]
    exes = [release / p.stem for p in cands if (release / p.stem).is_file()]
    pref = [e for e in exes if "strategy" in e.name.lower()]
    if pref:
        return pref[0]
    real = [e for e in exes if e.name not in ("roll_build", "build")]
    return real[0] if real else None


def run_replay_rust(proj_dir, out_dir, start, end, strat_name, symbols, data_dir=None):
    """执行 Rust 策略回测（兼容新旧两种引擎调用）

    - 新版横截面（config/{dir}/strategy.yaml 含 strategy_type）：单次调用，
      `--config config/{dir}/strategy.yaml`，不传 `--symbol`（引擎按 universe 多标的回测）；
    - 旧版 per-symbol（example.yaml/{SYMBOL}.yaml）：逐代币串行，`--symbol <SYM>`。
    """
    proj_dir = Path(proj_dir).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. 先编译（复用 target/release 二进制，避免反复 cargo run 重编）
    print(f"  🔨 编译 Rust 项目...")
    r = subprocess.run(["cargo", "build", "--release"], cwd=str(proj_dir))
    if r.returncode != 0:
        print(f"  ❌ cargo build 失败")
        return False

    # 横截面配置判定：config/{dir}/strategy.yaml 存在且含 strategy_type
    config_dir = proj_dir / "config" / strat_name
    crosssec_cfg = config_dir / "strategy.yaml"
    is_crosssec = False
    if crosssec_cfg.is_file():
        try:
            cfg = yaml.safe_load(crosssec_cfg.read_text(encoding="utf-8")) or {}
            is_crosssec = bool(cfg.get("strategy_type"))
        except Exception:
            is_crosssec = False

    # 回测二进制（仓内可能多个 [[bin]]，直接用构建产物避免 cargo run 歧义）
    exe = find_engine_binary(proj_dir)
    if exe is None:
        print(f"  ❌ 编译后未找到回测二进制（target/release/）")
        return False

    if is_crosssec:
        # 横截面：单次回测，由引擎按 universe 处理多标的
        warmup_days = read_warmup_days_rust(proj_dir, strat_name)
        warmup_start = (datetime.strptime(start, "%Y%m%d")
                        - timedelta(days=warmup_days)).strftime("%Y%m%d")
        trade_end = (datetime.strptime(end, "%Y%m%d")
                     + timedelta(days=1)).strftime("%Y%m%d")
        print(f"  🗓 [横截面] 交易区间 {start} ~ {end}（含当日），"
              f"预热起点 {warmup_start}（{warmup_days} 天，只加载不交易）")
        cmd = [
            str(exe), "backtest",
            "--config", str(crosssec_cfg.resolve()),
            "--start", start, "--end", trade_end,
            "--warmup-start", warmup_start,
            "--output-dir", str(out_dir),
        ]
        if data_dir:
            cmd += ["--data-dir", str(Path(data_dir).resolve())]
        print(f"  $ {' '.join(cmd)}")
        r = subprocess.run(cmd, cwd=str(proj_dir))
        if r.returncode != 0:
            print(f"  ❌ {strat_name}: 横截面回测失败 (exit {r.returncode})")
            return False
        print(f"  ✅ {strat_name}: 横截面回测完成")
        return True

    # 旧版：编译后直接用二进制执行，规避 cargo run 多 bin 歧义
    exe = find_engine_binary(proj_dir)
    if exe is None:
        print(f"  ❌ 编译后未找到回测二进制（target/release/）")
        return False
    return _run_replay_rust_legacy(proj_dir, out_dir, start, end, strat_name, symbols,
                                   data_dir, exe)


def _run_replay_rust_legacy(proj_dir, out_dir, start, end, strat_name, symbols,
                             data_dir, exe):
    """旧版 per-symbol 回测：逐代币执行。"""
    all_ok = True
    for symbol in symbols:
        # 定位配置：优先该代币的 {symbol}.yaml（启用 per-symbol 覆盖），
        # 其次 example.yaml，最后目录模式（部分仓库 example.yaml 含多 symbol，
        # 目录模式会因“每文件只能有一个 symbol”失败，故不作为首选）
        config_dir = proj_dir / "config" / strat_name
        if (config_dir / f"{symbol}.yaml").is_file():
            config_target = config_dir / f"{symbol}.yaml"
        elif (config_dir / "example.yaml").is_file():
            config_target = config_dir / "example.yaml"
        elif config_dir.is_dir():
            config_target = config_dir
        else:
            config_target = config_dir / f"{symbol}.yaml"
        if not Path(config_target).exists():
            print(f"  ❌ 找不到策略配置文件: config/{strat_name}/")
            return False

        # 交易窗口只含回放日：start=回放日，end=回放日+1（Rust 为开区间）。
        # warmup 只加载不交易：通过 --warmup-start 指到回放日 - warmup_days。
        warmup_days = read_warmup_days_rust(proj_dir, strat_name)
        warmup_start = (datetime.strptime(start, "%Y%m%d")
                        - timedelta(days=warmup_days)).strftime("%Y%m%d")
        trade_end = (datetime.strptime(end, "%Y%m%d")
                     + timedelta(days=1)).strftime("%Y%m%d")
        print(f"  🗓 交易区间 {start} ~ {end}（含当日），"
              f"预热起点 {warmup_start}（{warmup_days} 天，只加载不交易）")

        cmd = [
            str(exe), "backtest",
            "--config", str(config_target),
            "--symbol", symbol,
            "--start", start, "--end", trade_end,
            "--warmup-start", warmup_start,
            "--output-dir", str(out_dir),
        ]
        # 快照不含 data/（sync 排除），显式指向 replay 工作区 K线目录
        if data_dir:
            cmd += ["--data-dir", str(Path(data_dir).resolve())]
        print(f"  $ {' '.join(cmd)}")
        r = subprocess.run(cmd, cwd=str(proj_dir))
        if r.returncode != 0:
            print(f"  ❌ {symbol}: 回测失败 (exit {r.returncode})")
            all_ok = False
        else:
            print(f"  ✅ {symbol}: 回测完成")

    return all_ok


def main():
    ap = argparse.ArgumentParser(description="每日回放回测")
    ap.add_argument("--date", default=None, help="回放日期 YYYYMMDD，默认昨天")
    ap.add_argument("--config", default="config.yaml", help="配置文件路径")
    ap.add_argument("--snapshot-dir", default=None,
                    help="快照根目录（默认 <workspace>/snapshot，未配置 workspace 则 ./snapshot）")
    ap.add_argument("--output-dir", default=None,
                    help="回测结果根目录（默认 <workspace>/replay_outputs，未配置则 ./replay_outputs）")
    ap.add_argument("--start", default=None, help="回测开始日期，默认=date")
    ap.add_argument("--end", default=None, help="回测结束日期，默认=date")
    ap.add_argument("--data-dir", default=None,
                    help="K线根目录（默认取 config.yaml 顶层 data_dir，再回落 ./data/klines）")
    ap.add_argument("--frontend-out", default=None,
                    help="frontend-data 根目录（覆盖 config.yaml 的 frontend_data_dir；"
                         "为空则跳过看板生成）")
    ap.add_argument("--allow-external-data-dir", action="store_true",
                    help="允许 K 线目录位于 workspace 之外（仍禁止落在策略源目录内）")
    args = ap.parse_args()

    day = parse_day(args.date)
    start = args.start or day
    end = args.end or day
    config = load_config(args.config)

    # 统一工作区：config.workspace → REPLAY_WORKSPACE → cwd。
    # 绝对路径直接使用；相对路径（含默认子目录）以 workspace 为基准。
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

    data_dir = resolve_path(args.data_dir or config.get("data_dir"), "data/klines")
    allow_external = (args.allow_external_data_dir
                      or bool(config.get("allow_external_data_dir")))
    data_dir = ensure_data_dir_safe(data_dir, "K线目录(data_dir)", workspace,
                                    source_roots, allow_external=allow_external)
    if not data_dir.is_dir():
        sys.exit(f"❌ K线目录不存在: {data_dir}"
                 "（用 --data-dir、config.yaml 的 data_dir 或 workspace 指定）")
    print(f"  K线目录(data_dir): {data_dir}")

    snapshot_base = resolve_path(args.snapshot_dir, "snapshot") / day
    if not snapshot_base.is_dir():
        sys.exit(f"❌ 快照目录不存在: {snapshot_base}，请先运行 sync-exee.py")

    output_base = (resolve_path(args.output_dir, "replay_outputs") / day).resolve()
    ensure_not_under_sources(output_base, "回测输出目录", source_roots)
    output_base.mkdir(parents=True, exist_ok=True)

    print(f"=== replay 开始，日期 {day}，回测区间 {start} ~ {end} ===")

    seen = set()
    success, fail = 0, 0
    for (name, folder, lang, state_path, _host,
         entry_data_dir, remote_path) in iter_strategies(config):
        # 同名策略文件夹去重，避免重复回测
        if folder in seen:
            continue
        seen.add(folder)

        proj_dir = (snapshot_base / folder).resolve()
        print(f"\n--- {name} → {proj_dir} [lang={lang}] ---")

        if not proj_dir.is_dir():
            print(f"  ⚠ {name}: 快照不存在，跳过")
            fail += 1
            continue

        out_dir = output_base / folder

        if lang == "rust":
            # Rust 分支
            # 优先使用该进程自己的 K 线目录（约定 <path>/data/klines_<account>，
            # 已是引擎原生嵌套格式，只读且不触发 rename）；不存在则回退全局。
            entry_dir = derive_entry_data_dir(remote_path, state_path, entry_data_dir)
            rust_data_dir = data_dir
            if entry_dir is not None:
                if not entry_dir.is_absolute():
                    entry_dir = (workspace / entry_dir).resolve()
                else:
                    entry_dir = entry_dir.resolve()
                if entry_dir.is_dir():
                    rust_data_dir = ensure_data_dir_safe(
                        entry_dir, f"{name} K线目录", workspace, source_roots,
                        allow_external=allow_external)
                    print(f"  K线目录(entry): {rust_data_dir}")
                else:
                    print(f"  ⚠ {name}: 推导的 K线目录不可用，回退全局 data_dir")
            # state_path 中出现与 config/<group>/ 同名的段 → 优先该 group 下的配置，
            # 避免同仓扁平基线（config/<strategy>/）抢跑实盘配置。
            preferred_group = preferred_group_from_state(proj_dir, state_path)
            strat_names, symbols, families = collect_symbols_rust(
                proj_dir, klines_dir=rust_data_dir, preferred_group=preferred_group)
            # 仅回测当日确实在跑的策略族（避免误跑 CTP/模板/教学等无关配置）。
            # 来源含组合账本，零仓位零信号的在跑策略也会被纳入，无需手工白名单。
            live_fams = collect_live_families(resolve_path(None, "replay_data") / day)
            # 兜底：replay_extra 精确名单，仅用于「在跑但账本/留痕都没同步到」的极端缺口。
            extra = {str(x).strip().lower() for x in (config.get("replay_extra") or [])}
            if live_fams or extra:
                def _matches(strat_id: str) -> bool:
                    sid = strat_id.strip().lower()
                    fam = families.get(strat_id) or sid.split("/")[-1]
                    if sid in extra or fam in extra:
                        return True
                    # 用策略族名（strategy_type / strategy_id 段）匹配，
                    # 不再用配置组目录名（组名与策略族名可能完全不同）。
                    # 单向前缀保留：族名可扩展（<family>_probe 匹配 <family>）。
                    return any(fam == f or fam.startswith(f) for f in live_fams)
                strat_names = [s for s in strat_names if _matches(s)]
                if not strat_names:
                    print(f"  ⚠ {name}: 快照配置与实盘运行策略族不匹配 "
                          f"(live={','.join(sorted(live_fams))})，跳过")
                    fail += 1
                    continue
            if not strat_names or not symbols:
                print(f"  ⚠ {name}: Rust 快照无可回测策略/代币，跳过")
                fail += 1
                continue
            print(f"  策略: {','.join(strat_names)}")
            print(f"  代币: {','.join(symbols)}")

            # 逐策略回测（横截面单次多标的 / 旧版逐代币，由 run_replay_rust 内部分派）
            for strat_name in strat_names:
                if run_replay_rust(proj_dir, out_dir, start, end, strat_name, symbols,
                                   data_dir=rust_data_dir):
                    print(f"  ✅ {strat_name}: 回测完成 → replay_outputs/{day}/{folder}/")
                    success += 1
                else:
                    print(f"  ❌ {strat_name}: 回测失败")
                    fail += 1
            continue

        # Python 分支（现有逻辑不变）
        batch_script = proj_dir / "scripts" / "run_backtest_batch.sh"
        if not batch_script.is_file():
            print(f"  ⚠ {name}: 缺少 scripts/run_backtest_batch.sh，跳过")
            fail += 1
            continue

        venv_python = ensure_venv(proj_dir)
        if venv_python is None:
            print(f"  ❌ {name}: venv 创建失败")
            fail += 1
            continue

        strat_names, symbols = collect_strategy_symbols(proj_dir)
        if not strat_names or not symbols:
            print(f"  ⚠ {name}: 快照无可回测策略/代币（缺 strategies/*/overrides/），跳过")
            fail += 1
            continue
        print(f"  策略: {','.join(strat_names)}")
        print(f"  代币: {','.join(symbols)}")

        ensure_klines_link(proj_dir, data_dir)
        ensure_backtest_profile(proj_dir, start, end, out_dir)

        cmd = ["bash", str(batch_script),
               "--strategies", ",".join(strat_names),
               "--symbols", ",".join(symbols),
               "--profile", "backtest",
               "--start", start, "--end", end,
               "--yes"]
        print(f"  $ {' '.join(cmd)}")
        r = subprocess.run(cmd, cwd=str(proj_dir), env=with_venv_env(venv_python))

        if r.returncode == 0:
            print(f"  ✅ {name}: 回测完成 → replay_outputs/{day}/{folder}/")
            success += 1
        else:
            print(f"  ❌ {name}: 回测失败 (exit {r.returncode})")
            fail += 1

    # Phase 7: 看板数据生成（条件：config.frontend_data_dir 或 --frontend-out 非空）
    frontend_out = str(args.frontend_out or config.get("frontend_data_dir") or "").strip()
    if frontend_out and success > 0:
        generator = Path(__file__).with_name("generate-kanban-data.py")
        if not generator.is_file():
            print(f"  ⚠ 未找到生成器: {generator}，跳过 frontend-data")
        else:
            frontend_abs = resolve_path(frontend_out, "frontend-data")
            ensure_not_under_sources(frontend_abs, "frontend-data 输出目录", source_roots)
            cmd = [sys.executable, str(generator), "--date", day,
                   "--out", str(frontend_abs),
                   "--replay-data", str(resolve_path(None, "replay_data")),
                   "--replay-outputs", str(resolve_path(args.output_dir, "replay_outputs")),
                   "--snapshot", str(resolve_path(args.snapshot_dir, "snapshot")),
                   "--klines", str(data_dir)]
            if config.get("frontend_include_unfilled"):
                cmd.append("--include-unfilled")
            print("\n=== Phase 7: 生成 frontend-data ===")
            print(f"  $ {' '.join(cmd)}")
            rc = subprocess.run(cmd).returncode
            if rc == 0:
                print(f"  ✅ frontend-data → {frontend_abs}/{day}/")
            else:
                print(f"  ❌ frontend-data 生成失败 (exit {rc})")
                fail += 1
    elif not frontend_out:
        print("  ⚠ 未配置 frontend_data_dir（或 --frontend-out），跳过看板数据生成")

    print(f"\n=== 完成: {success} 成功, {fail} 失败 ===")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
