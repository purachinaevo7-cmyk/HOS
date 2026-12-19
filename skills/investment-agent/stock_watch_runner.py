"""Production entrypoint for HOS Stock Watch.

This is the only production entrypoint. It keeps public code and private
household data separate: the private profile is loaded in memory, Discord is
the sole detailed destination, and CI/log/diagnostic outputs are value-free.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import daily_stock_check as legacy
import daily_stock_check_v3 as v3
import discord_report
import stock_fetcher
from dividend_tracker import annual_dividend_summary
from earnings_assessment import apply_earnings_assessments
from execution_reconciliation import reconcile_private_holdings
from manual_logic import evaluate_manual_logic_candidates
from official_ir import ingest_official_ir_sources
from notification_diff import build_private_notification_state, diff_private_notification_state
from portfolio_simulation import simulate_completion
from replacement_assessment import evaluate_private_replacement_book, load_policy as load_replacement_policy
from household_runtime import (
    apply_household_funding_gates,
    apply_private_policy,
    hydrate_environment,
    load_private_earnings_book,
    load_private_manual_logic_strategy,
    load_private_profile,
    load_private_strategy,
    private_account_labels,
    private_jp_watchlist,
    publish_runtime_asset_snapshot,
)
from jpx_trade_date import is_jpx_cash_session, latest_finished_jpx_cash_session
from notifier import DiscordNotifier, GitHubSummaryNotifier


BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parents[1]
DATA_DIR = BASE_DIR / "data" / "daily_prices"
DIAGNOSTIC_PATH = ROOT_DIR / "outputs" / "stock-watch-diagnostic.json"
PUBLIC_POLICY_PATH = BASE_DIR / "config" / "portfolio_policy.json"
PUBLIC_STRATEGY_TEMPLATE_PATH = BASE_DIR / "config" / "strategies" / "strategy.example.json"
REPLACEMENT_POLICY_PATH = BASE_DIR / "config" / "replacement_policy.json"

HOUSEHOLD_BLOCK_LABELS = {
    "HOUSEHOLD_CASH_REQUIRED": "世帯現預金未設定",
    "PROTECTED_CASH_FLOOR_REQUIRED": "現金防衛ライン未設定",
    "PROTECTED_CASH_FLOOR_BREACH": "現金防衛ライン割れ",
    "EXISTING_POSITION_REQUIRED": "既存保有確認",
    "ACCOUNT_TRANSFER_REQUIRED": "補完資金の入金待ち",
    "ACCOUNT_TAXABLE_GIFTS_YTD_REQUIRED": "資金移管累計未設定",
    "GIFT_TAX_REVIEW_REQUIRED": "資金移管の税務確認",
    "EARNINGS_AUDIT_REQUIRED": "HOS決算監査待ち",
    "EARNINGS_NEUTRAL": "決算様子見",
    "EARNINGS_NEGATIVE": "決算悪化・購入停止",
}


def _install_calendar_guard() -> None:
    legacy._is_jpx_session = is_jpx_cash_session
    stock_fetcher._is_jpx_session = is_jpx_cash_session


def _public_decision_fingerprint(profile_revision: str = "") -> str:
    """Hash public logic plus an operator-declared, non-financial revision.

    The private profile itself is never fingerprinted. ``notification_revision``
    is intentionally a manual opaque value so an operator can request a same-day
    re-evaluation after changing private facts without leaking those facts.
    """
    digest = hashlib.sha256()
    for path in (
        Path(__file__),
        BASE_DIR / "manual_logic.py",
        BASE_DIR / "earnings_assessment.py",
        BASE_DIR / "household_runtime.py",
        BASE_DIR / "strategy_plan.py",
        BASE_DIR / "discord_report.py",
        PUBLIC_POLICY_PATH,
        PUBLIC_STRATEGY_TEMPLATE_PATH,
    ):
        try:
            digest.update(str(path.relative_to(ROOT_DIR)).encode("utf-8"))
            digest.update(path.read_bytes())
        except OSError:
            digest.update(f"MISSING:{path.name}".encode("utf-8"))
    digest.update(f"PRIVATE_PROFILE_REVISION:{profile_revision}".encode("utf-8"))
    return digest.hexdigest()[:16]


def _annotate_live_household_targets(strategy: dict, profile: dict) -> dict:
    """Use verified private holdings for concentration calculations in memory."""
    household: dict[str, int] = {}
    by_owner: dict[tuple[str, str], int] = {}
    for holding in profile.get("holdings", []) if isinstance(profile, dict) else []:
        if not holding.get("verified", True):
            continue
        ticker, owner = str(holding.get("ticker") or ""), str(holding.get("owner") or "")
        try:
            shares = int(float(holding.get("shares") or 0))
        except (TypeError, ValueError):
            continue
        if not ticker:
            continue
        household[ticker] = household.get(ticker, 0) + shares
        by_owner[(owner, ticker)] = by_owner.get((owner, ticker), 0) + shares
    for account_name, account in strategy.get("accounts", {}).items():
        for order in account.get("orders", []):
            ticker = str(order.get("ticker") or "")
            existing_household = household.get(ticker, 0)
            existing_account = by_owner.get((str(account_name), ticker), 0)
            order["household_existing_shares_live"] = existing_household
            if order.get("household_target_after_completion") is not None:
                continue
            if order.get("target_additional_shares") is not None:
                target = existing_household + int(order["target_additional_shares"])
            elif order.get("target_total_shares") is not None:
                target = existing_household - existing_account + int(order["target_total_shares"])
            elif order.get("target_shares") is not None:
                target = existing_household - existing_account + int(order["target_shares"])
            else:
                continue
            order["household_target_after_completion"] = max(0, target)
    return strategy


def _postprocess_earnings_blocks(signals, strategy):
    """Translate assessment states into additional blocks; never clear a gate."""
    lookup = {(str(account_name), str(order.get("ticker"))): order for account_name, account in strategy.get("accounts", {}).items() for order in account.get("orders", [])}
    result = []
    for signal in signals:
        order = lookup.get((str(getattr(signal, "account", "")), str(getattr(signal, "ticker", ""))), {})
        review_state = str(order.get("earnings_review_status") or "")
        blocks = [block for block in (getattr(signal, "blocks", []) or []) if block != "EARNINGS_REVIEW_REQUIRED"]
        if order.get("earnings_wait") and not order.get("earnings_reviewed_ok"):
            blocks.append({"NEGATIVE": "EARNINGS_NEGATIVE", "NEUTRAL": "EARNINGS_NEUTRAL"}.get(review_state, "EARNINGS_AUDIT_REQUIRED"))
        result.append(replace(signal, blocks=sorted(set(blocks))))
    return result


def _postprocess_execution_reconciliation(signals, strategy):
    """Stop every pending step for an unconfirmed execution mismatch."""
    lookup = {
        (str(account), str(order.get("ticker") or "")): order
        for account, account_data in strategy.get("accounts", {}).items()
        for order in account_data.get("orders", [])
    }
    result = []
    for signal in signals:
        order = lookup.get((str(getattr(signal, "account", "")), str(getattr(signal, "ticker", ""))), {})
        if not order.get("execution_reconciliation_required") or getattr(signal, "status", "") == "COMPLETED":
            result.append(signal)
            continue
        blocks = sorted(set(list(getattr(signal, "blocks", []) or []) + ["EXECUTION_RECONCILIATION_REQUIRED"]))
        if getattr(signal, "actionability", "") == "READY":
            result.append(replace(signal, status="BLOCKED_AT_LIMIT", purchase_flag="REVIEW_REQUIRED", actionability="DRAFT", blocks=blocks))
        else:
            result.append(replace(signal, actionability="DRAFT", blocks=blocks))
    return result


def _full_financial_assets_for_authority(snapshot: dict) -> float | None:
    """Return a concentration denominator only when the private tally is complete."""
    if not isinstance(snapshot, dict) or not snapshot.get("complete"):
        return None
    try:
        value = float(snapshot.get("current_financial_assets_jpy"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _strategy_has_registered_orders(strategy: Mapping[str, Any]) -> bool:
    """Avoid advertising a review panel for an empty fail-closed placeholder."""
    accounts = strategy.get("accounts", {}) if isinstance(strategy, Mapping) else {}
    return any(
        isinstance(account, Mapping) and isinstance(account.get("orders"), list) and account.get("orders")
        for account in accounts.values()
    ) if isinstance(accounts, Mapping) else False


def _private_profile_runtime_notices(profile: dict, strategy: dict, *, manual_logic_available: bool = False) -> list[str]:
    """Return only non-financial, non-identifying migration notices for Discord."""
    import_state = str(profile.get("_runtime_private_strategy_import_state") or "")
    if import_state == "INVALID":
        return ["⚠️ HOS側：登録戦略Secretの形式不備のため、購入判定を安全停止中"]
    if import_state == "ACCOUNT_BINDING_REQUIRED":
        if manual_logic_available:
            return ["ℹ️ HOS側：口座別の発注安全判定は保留。総合買い判断を手動確認用に表示中"]
        return ["⚠️ HOS側：登録戦略SecretとPrivate Profileの口座照合が必要なため、購入判定を安全停止中"]
    lock_reason = str(strategy.get("runtime_profile_lock_reason") or "")
    if lock_reason:
        return ["⚠️ HOS側：Private Profileの登録戦略が未移行のため、購入判定を安全停止中"]
    if profile.get("_runtime_profile_migration_state") == "LEGACY_ACCOUNT_IDS_NORMALIZED":
        return ["ℹ️ HOS側：旧口座IDを内部で安全に移行済み。次回Secret更新時にProfile v2へ更新してください"]
    if profile.get("_runtime_profile_migration_state") == "ACCOUNT_ID_MIGRATION_REQUIRED":
        return ["⚠️ HOS側：Private Profileの口座ID移行が必要なため、購入判定を安全停止中"]
    return []


from decimal import Decimal
from math import isfinite

from earnings_assessment import POSITIVE, assess_snapshot
from jpx_trade_date import previous_jpx_cash_session


def review_reason(ticker, reviews, audit, day):
    snapshot = reviews.get(ticker) or {}
    if not isinstance(snapshot, dict):
        return "IR未確認"
    flags = {str(flag).upper() for flag in snapshot.get("hard_flags") or []}
    if str(snapshot.get("dividend_status")).upper() == "LOWERED" or flags.intersection(
        {"DIVIDEND_CUT", "DIVIDEND_SUSPENDED", "MATERIAL_IMPAIRMENT", "MAJOR_IMPAIRMENT"}
    ):
        return "減配・減損等を再評価"
    if str(snapshot.get("guidance_status")).upper() == "LOWERED":
        return "下方修正・指値再計算"
    if audit.get(ticker) in {"IR_FETCH_OR_VALIDATION_FAILED", "OFFICIAL_SOURCE_REQUIRED"}:
        return "IR未確認"
    try:
        result = assess_snapshot(ticker, snapshot, as_of=day)
        if result.state == POSITIVE and result.report_date <= day.isoformat():
            return ""
    except (TypeError, ValueError, AttributeError):
        pass
    return "決算要確認"


def session_high(frame, days, close):
    rows = {stamp.date(): row for stamp, row in frame.iterrows() if stamp.date() in days}
    if len(rows) != 20 or abs(float(rows[days[0]]["Close"]) - close) > 0.01:
        raise ValueError("incomplete or mismatched prices")
    highs = []
    for row in rows.values():
        high, last = float(row["High"]), float(row["Close"])
        if not (isfinite(high) and 0 < last <= high):
            raise ValueError("invalid prices")
        highs.append(high)
    return max(highs)


def drawdown_label(close, high):
    drop = (Decimal(str(high)) - Decimal(str(close))) * 100 / Decimal(str(high))
    if drop >= 20:
        return drop, "原因精査後に追加検討"
    if drop >= 15:
        return drop, "分割検討"
    if drop >= 10:
        return drop, "再評価"
    return drop, ""


def pullback_report(result, reasons, candidates):
    import yfinance as yf

    day = result.trade_date
    days = [day]
    for _ in range(19):
        days.append(previous_jpx_cash_session(days[-1]))
    prices = {str(row.code): row for row in result.prices if str(row.code).isdigit()}
    if not prices:
        return "20営業日高値比：国内株データ未取得"
    symbols = [code + ".T" for code in prices]
    data = yf.download(symbols, period="3mo", group_by="ticker", auto_adjust=False,
                       progress=False, threads=4, timeout=8)
    limits = {}
    for candidate in candidates:
        if candidate.limit_price and candidate.limit_price > 0:
            limits.setdefault(candidate.ticker, set()).add(candidate.limit_price)
    missing = {str(row.code) for row in result.missing if str(row.code).isdigit()}
    events = []
    for code, row in prices.items():
        try:
            if row.price_date != day or not isfinite(row.close) or row.close <= 0:
                raise ValueError("stale quote")
            frame = data[code + ".T"] if data.columns.nlevels > 1 else data
            high = session_high(frame, days, row.close)
            drop, label = drawdown_label(row.close, high)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            missing.add(code)
            if code in limits:
                events.append((True, False, 0, f"{code} {row.name} 高値比未取得・保留 {reasons.get(code) or '価格要確認'}"))
            continue
        targets = sorted(limits.get(code, ()))
        reached = any(row.close <= limit for limit in targets)
        reason = reasons.get(code, "IR未確認")
        if not label and not reached and code not in limits:
            continue
        status = "保留・" + reason if reason else label or ("登録水準到達・再評価" if reached else "価格待ち")
        target = " 登録指値" + "/".join(f"{p:g}" for p in targets) if targets else ""
        if targets:
            target += f"（100株 {targets[0]*100:,.0f}円〜）"
        if reached:
            target += " 到達"
        line = f"{code} {row.name} 終値{row.close:g} 高値{high:g}（−{drop:.2f}%）{status}{target}"
        events.append((not reached, code not in limits, -drop, line))
    lines = [f"【20営業日高値比・手動確認】{day:%m/%d} 掲載候補{len(events)}件｜未取得{len(missing)}件",
             "−10%再評価／−15%分割／−20%原因精査。配分目安30・30・40%。発注可否は口座判定優先"]
    if missing:
        lines.append("要確認 " + " ".join(sorted(missing)))
    lines.extend(event[-1] for event in sorted(events)[:15])
    if len(events) > 15:
        lines.append(f"ほか{len(events)-15}件（登録水準到達を優先表示）")
    lines.append("約定・残枠を確認。寄りと安値更新中は待機。追い買いせず当日指値は1日1件まで")
    return "\n".join(lines)



def _private_watch_plan(result, reviews, reasons):
    """Read optional notification-only settings. Never log the payload."""
    raw = os.getenv("HOS_JPX_PLAN_2027", "").strip()
    if not raw:
        return {}, ""
    plan = json.loads(raw)
    day = result.trade_date
    year = plan["year"]
    periods, sectors = plan["periods"], plan["sectors"]
    if (len(periods) != 6 or sum(periods) != 100 or sum(sectors.values()) != 100
            or any(type(x) is not int or x < 0 for x in periods + list(sectors.values()))
            or len(plan["rows"]) != 12 or year != 2027):
        raise ValueError("invalid plan")
    if day.year > year:
        raise ValueError("expired plan")
    k = (day.month - 1) // 2 if day.year == year else 0
    lines = [f"【{year}年 監視計画】{day:%m/%d}｜{plan['asof']}基準・発注保留",
             f"{2*k+1}〜{2*k+2}月の上限目安 {periods[k]}%｜年初から2か月ごと " +
             "/".join(map(str, periods)) + "%（未使用分繰越可）",
             "配分上限目安 " + " ".join(f"{name}{value}%" for name, value in sectors.items()),
             plan["note"], "約定・残枠は要確認。初回/2回目/深押し 30/30/40%。距離は初回・再検討水準比。"]
    quotes = {str(q.code): q for q in result.prices if q.price_date == day}
    holds = {}
    for code, name, targets, pe in plan["rows"]:
        if (not code.isdigit() or code in holds or len(targets) not in (0, 1, 3)
                or any(type(p) is not int or p <= 0 for p in targets)):
            raise ValueError("invalid row")
        quote = quotes.get(code)
        price = quote.close if quote else None
        valid = price and isfinite(price) and price > 0
        row = f"{code} {name} " + (f"終値{price:g}" if valid else "終値未取得")
        reason = reasons.get(code) or ""
        report_date = (reviews.get(code) or {}).get("report_date")
        if targets and report_date and str(report_date) > plan["asof"]:
            reason = reason or "新決算・再計算待ち"
            row += " 旧水準無効"
        elif targets:
            row += (" 参考指値" if len(targets) == 3 else " 再検討のみ") + "/".join(map(str, targets))
            if pe:
                row += f" PER上限{pe:g}倍"
            if valid:
                row += f" {100*(price/targets[0]-1):+.1f}%"
                if price <= targets[0]:
                    row += " 到達"
            row += f" 100株{targets[0]*100:,}円"
        else:
            row += " 評価見直し待ち"
        holds[code] = reason or "約定・残枠要確認"
        lines.append(row + (" 保留・" + reason if reason else ""))
    return holds, "\n".join(lines)


def _discord_parts(report):
    while len(report) > 1900:
        cut = report.rfind("\n", 1, 1901)
        if cut < 1:
            cut = 1900
        yield report[:cut]
        report = report[cut:].lstrip("\n")
    if report:
        yield report


def _install_household_runtime(profile: dict, dividends, simulation, earnings_ir_audit=()) -> None:
    base_strategy_watchlist = v3.strategy_watchlist
    base_evaluate_strategy = v3.evaluate_strategy
    base_render_v3 = v3._render_v3
    base_progress_lines = discord_report._progress_lines
    private_strategy = load_private_strategy(profile)
    manual_logic_strategy = load_private_manual_logic_strategy(profile)
    # The overall investment review is always useful for a human.  When a
    # strategy-only Secret cannot be account-bound, use its anonymised clone;
    # otherwise use the normal registered strategy.  It remains display-only.
    investment_review_strategy = manual_logic_strategy if _strategy_has_registered_orders(manual_logic_strategy) else (
        private_strategy if _strategy_has_registered_orders(private_strategy) else {}
    )
    runtime_notices = _private_profile_runtime_notices(
        profile,
        private_strategy,
        manual_logic_available=bool(investment_review_strategy),
    )
    private_strategy, reconciliation_audit = reconcile_private_holdings(profile, private_strategy)
    private_strategy["execution_reconciliation_audit"] = [finding.to_dict() for finding in reconciliation_audit]
    replacement_verdicts = {
        ticker: verdict.decision
        for ticker, verdict in evaluate_private_replacement_book(profile, load_replacement_policy(REPLACEMENT_POLICY_PATH)).items()
    }
    earnings_book, runtime_earnings_ir_audit = ingest_official_ir_sources(profile, load_private_earnings_book(profile))
    ir_status_by_ticker = {
        str(getattr(item, "ticker", "")): str(getattr(item, "status", ""))
        for item in runtime_earnings_ir_audit
        if str(getattr(item, "ticker", ""))
    }
    account_labels = private_account_labels(profile)

    def load_private_strategy_only(_path):
        strategy = _annotate_live_household_targets(json.loads(json.dumps(private_strategy)), profile)
        return apply_earnings_assessments(strategy, earnings_book)

    def strategy_watchlist_with_private(strategy):
        return v3.merge_watchlists(
            base_strategy_watchlist(strategy),
            base_strategy_watchlist(investment_review_strategy),
            private_jp_watchlist(profile),
        )

    def evaluate_strategy_with_household_gates(strategy, japanese_prices, policy=None, env=None):
        snapshot = publish_runtime_asset_snapshot(profile, japanese_prices)
        effective_policy = dict(policy or {})
        # A partial valuation must never clear the registered-strategy
        # concentration gate.  This is intentionally stricter than a progress
        # display, which may show confirmed partial assets separately.
        live_assets = _full_financial_assets_for_authority(snapshot)
        if live_assets is not None:
            effective_policy["current_financial_assets"] = float(live_assets)
        signals = base_evaluate_strategy(strategy, japanese_prices, policy=effective_policy, env=env)
        processed = _postprocess_earnings_blocks(signals, strategy)
        processed = _postprocess_execution_reconciliation(processed, strategy)
        return apply_household_funding_gates(processed, strategy, env=env)

    reasons = {}
    latest_logic_candidates = []

    def render_with_private_context(universe, policy, strategy, result, mode, data_dir):
        nonlocal latest_logic_candidates
        snapshot = publish_runtime_asset_snapshot(profile, result.prices)
        if investment_review_strategy:
            assessed_logic_strategy = apply_earnings_assessments(investment_review_strategy, earnings_book)
            latest_logic_candidates = evaluate_manual_logic_candidates(
                assessed_logic_strategy,
                result.prices,
                financial_assets_jpy=_full_financial_assets_for_authority(snapshot),
                holdings=profile.get("holdings", []) if isinstance(profile, dict) else [],
                investment_reviews=profile.get("investment_reviews", {}) if isinstance(profile, dict) else {},
                dividend_forecasts=profile.get("dividend_forecasts", {}) if isinstance(profile, dict) else {},
                earnings_book=earnings_book,
                ir_audit_status=ir_status_by_ticker,
            )
        else:
            latest_logic_candidates = []
        reasons.clear()
        for quote in result.prices:
            code = str(quote.code)
            if code.isdigit():
                try:
                    reasons[code] = review_reason(code, earnings_book.get("reviews", {}), ir_status_by_ticker, result.trade_date)
                except Exception:
                    reasons[code] = "IR未確認"
        try:
            holds, plan_text = _private_watch_plan(result, earnings_book.get("reviews", {}), reasons)
        except Exception:
            holds = {code: "設定要確認" for code in reasons}
            plan_text = "監視計画の形式・期限を確認。国内株の判断保留"
        reasons.update(holds)
        latest_logic_candidates = [
            replace(row, status="REVIEW_REQUIRED", blocks=list(row.blocks or []) + ["EARNINGS_REVIEW_REQUIRED"])
            if row.status in {"BUY_CONSIDER", "CONDITIONAL_CONSIDER"} and reasons.get(row.ticker)
            else row for row in latest_logic_candidates if row.ticker not in holds
        ]
        report = base_render_v3(universe, apply_private_policy(policy, profile), strategy, result, mode, data_dir)
        try:
            panel = pullback_report(result, reasons, latest_logic_candidates)
        except Exception:
            panel = "20営業日高値比：データ未取得・要確認"
        if plan_text:
            report = "【既存口座計画】重複銘柄の旧指値は使用不可。監視計画を優先\n" + report
        return "\n".join(filter(None, [plan_text, report, panel]))

    def progress_lines_with_confirmed_partial(policy, strategy, signals):
        lines = base_progress_lines(policy, strategy, signals)
        for index, line in enumerate(lines):
            if not line.startswith("配当 "):
                continue
            suffix = f"｜未確定：{dividends.current_unconfirmed_count}件" if dividends.current_unconfirmed_count else ""
            target = dividends.target_annual_dividend_jpy
            target_text = discord_report._compact_yen(target)
            percent = ""
            if target:
                percent = f"（{dividends.current_ordinary_cash_jpy / target * 100:.1f}%）"
            lines[index] = f"配当 現在確認済み {discord_report._compact_yen(dividends.current_ordinary_cash_jpy)} / {target_text}/年{percent}{suffix}"
            projected_suffix = f"｜未確定：{dividends.projected_unconfirmed_count}件" if dividends.projected_unconfirmed_count else ""
            lines[index + 1:index + 1] = [
                f"購入計画完了後 {discord_report._compact_yen(dividends.projected_ordinary_cash_jpy)}/年{projected_suffix}",
                f"計画による増加 +{discord_report._compact_yen(dividends.plan_increment_ordinary_jpy)}/年",
            ]
            if dividends.target_shortfall_jpy is not None:
                lines.insert(index + 3, f"目標まで残り {discord_report._compact_yen(dividends.target_shortfall_jpy)}/年")
            plan_cost = discord_report._compact_yen(simulation.plan_cost_jpy)
            plan_assets = discord_report._compact_yen(simulation.plan_financial_assets_jpy)
            lines.insert(index + 4, f"FY購入計画実行後（買付予定 {plan_cost}｜資産は再配分のため {plan_assets}）")
            if simulation.asset_shortfall_jpy is not None:
                lines.insert(index + 5, f"資産目標まで残り {discord_report._compact_yen(simulation.asset_shortfall_jpy)}")
            if simulation.plan_top_holding_weight is not None:
                lines.insert(index + 6, f"計画後上位銘柄比率 {simulation.plan_top_holding_weight * 100:.1f}%")
            break
        if os.getenv("HOS_CURRENT_FINANCIAL_ASSETS_JPY", "").strip():
            return lines
        partial_raw = os.getenv("HOS_CONFIRMED_INVESTED_ASSETS_JPY", "").strip()
        if not partial_raw:
            return lines
        try:
            partial = float(partial_raw)
        except ValueError:
            return lines
        missing_count = len([item for item in os.getenv("HOS_FINANCIAL_ASSETS_MISSING_ITEMS", "").split(",") if item])
        suffix = f"｜未確定：{missing_count}件" if missing_count else ""
        lines.insert(2, f"確認済み投資資産 {discord_report._compact_yen(partial)}{suffix}")
        return lines

    def render_discord_with_private_labels(**kwargs):
        kwargs["signals"] = [
            replace(signal, actionability="DRAFT", status="BLOCKED_AT_LIMIT", purchase_flag="REVIEW_REQUIRED",
                    blocks=sorted(set(list(signal.blocks or []) + ["EARNINGS_REVIEW_REQUIRED"])))
            if getattr(signal, "actionability", "") == "READY" and reasons.get(str(signal.ticker))
            else signal for signal in kwargs.get("signals", [])
        ]
        current_state = build_private_notification_state(kwargs.get("strategy", {}), kwargs.get("signals", []), dividends, replacement_verdicts)
        # This is retained only in process memory. Persisting notification state
        # is an operator-selected private-store concern, never a git/Actions
        # artifact concern.
        profile["_runtime_notification_state"] = current_state
        changes = diff_private_notification_state(profile.get("notification_state"), current_state)
        return discord_report.render_discord_report(
            **kwargs,
            account_labels=account_labels,
            changes=changes,
            system_notices=runtime_notices,
            logic_candidates=latest_logic_candidates,
        )

    discord_report.BLOCK_LABELS.update(HOUSEHOLD_BLOCK_LABELS)
    discord_report._progress_lines = progress_lines_with_confirmed_partial
    v3.load_strategy = load_private_strategy_only
    v3.strategy_watchlist = strategy_watchlist_with_private
    v3.evaluate_strategy = evaluate_strategy_with_household_gates
    v3._render_v3 = render_with_private_context
    v3.render_discord_report = render_discord_with_private_labels


def _load_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _already_complete(slot: str, fingerprint: str) -> bool:
    current = _load_json(DIAGNOSTIC_PATH)
    return current.get("slot") == slot and current.get("decision_fingerprint") == fingerprint and current.get("status") == "success"


def _write_diagnostic(*, slot: str, mode: str, trade_date, decision_fingerprint: str, delivery_confirmed: bool, private_profile_loaded: bool) -> dict:
    daily = _load_json(DATA_DIR / f"{trade_date.isoformat()}.json")
    prices, missing = daily.get("prices") or [], daily.get("missing") or []
    payload = {
        "slot": slot,
        "mode": mode,
        "decision_fingerprint": decision_fingerprint,
        "checked_at": datetime.now(ZoneInfo("UTC")).isoformat(),
        "status": "success" if delivery_confirmed and prices and not missing else "degraded" if delivery_confirmed else "failure",
        "discord_delivery_confirmed": delivery_confirmed,
        "private_profile_loaded": private_profile_loaded,
        "trade_date": trade_date.isoformat(),
        "market_price_count": len(prices),
        "market_missing_count": len(missing),
        "market_data_status": "complete" if prices and not missing else "incomplete",
        "retry_required": bool(missing) or not bool(prices),
        "privacy": "no-household-values-or-identifiers",
    }
    DIAGNOSTIC_PATH.parent.mkdir(parents=True, exist_ok=True)
    DIAGNOSTIC_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def run(mode: str, force: bool = False) -> int:
    _install_calendar_guard()
    profile = load_private_profile()
    hydrate_environment(profile)
    dividends = annual_dividend_summary(profile)
    simulation = simulate_completion(profile, dividends)
    if profile:
        os.environ["HOS_CURRENT_ANNUAL_DIVIDEND_JPY"] = f"{dividends.current_ordinary_cash_jpy:.0f}"
    # Any registered official IR source is refreshed before assessment. A
    # retrieval/validation failure produces NEEDS_DATA and therefore closes the
    # earnings gate; no third-party source can clear it.
    _install_household_runtime(profile, dividends, simulation)
    now_jst = datetime.now(ZoneInfo("Asia/Tokyo"))
    trade_date = latest_finished_jpx_cash_session(now_jst)
    profile_revision = str(profile.get("notification_revision") or "") if isinstance(profile, dict) else ""
    slot, fingerprint = f"{trade_date.isoformat()}-{mode}", _public_decision_fingerprint(profile_revision)
    print(f"Stock Watch production runner: trade_date={trade_date} mode={mode}")
    if not force and _already_complete(slot, fingerprint):
        print("Duplicate notification skipped for the completed trade-date slot.")
        return 0

    report = v3.run(mode=mode, trade_date=trade_date)
    delivered = False
    try:
        notifier = DiscordNotifier()
        for part in _discord_parts(report):
            notifier.notify(part)
        delivered = True
    except Exception:
        # Do not include exception bodies: a provider can reflect request context.
        delivered = False
    mode_label = "morning-retry" if mode == v3.MORNING_RETRY else "evening"
    diagnostic = _write_diagnostic(slot=slot, mode=mode, trade_date=trade_date, decision_fingerprint=fingerprint, delivery_confirmed=delivered, private_profile_loaded=bool(profile))
    GitHubSummaryNotifier().notify(discord_report.render_public_summary(trade_date=trade_date, mode_label=mode_label, delivery_confirmed=delivered, private_profile_loaded=bool(profile)))
    print(json.dumps(diagnostic, ensure_ascii=False))
    if not delivered:
        raise RuntimeError("Discord delivery failed")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=[v3.EVENING, v3.MORNING_RETRY], required=True)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run(args.mode, args.force))


if __name__ == "__main__":
    main()
