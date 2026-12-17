"""
ml_trainer.py
=============
Trains the XGBoost ML validator models (day + swing) for the active
market. Run manually with:

    TRADING_MARKET=US python -m ml_trainer [--mode day|swing|both]

(In production the trainer agent runs this daily pre-open; see
agents/trainer.py. A manual run is the way to publish matching-schema
bundles immediately after a schema change -- until then ai_validator
refuses the old bundle and, with FAIL_CLOSED_ENTRIES on, new entries
stay blocked.)

Phase 1 chunk 2 (2026-12-17) changed what the model learns and how it
is validated:

- Labels are triple-barrier (labels.py): which of profit-lock /
  ATR-dynamic hard stop / time-EOD exit is touched first, with
  barrier parameters read from config.risk -- the same values live
  exits use. Replaces point-to-point "+0.75% at +36 bars" (day) and
  "+1% at +5 days" (swing), which described trades the exit system
  never takes.
- Validation is purged, embargoed, time-ordered CV (ml_cv.py) over
  samples pooled across symbols, replacing TimeSeriesSplit over a
  symbol-major concatenation (folds sliced symbol blocks, labels
  leaked across the split). Per-fold AUC and Brier (raw and
  calibrated) are logged and saved to data/ml_metrics_{MARKET}_{mode}.json
  -- a training run never succeeds silently.
- Calibration stays isotonic on out-of-fold predictions (the existing
  approach; with thousands of OOF rows isotonic's flexibility beats
  Platt's parametric assumption, and switching calibrators would
  confound the label change). Per-fold calibrated Brier uses a
  leave-one-fold-out calibrator so the fold's own rows never fit the
  curve that scores them.
- sentiment_score is dropped (feature schema v2, 10 features). The
  bundle stamps feature_columns + schema_version; ai_validator
  refuses mismatched bundles instead of serving misaligned inputs.
- US training bars come from Alpaca on the shared feed
  (config.alpaca.data_feed, default iex -- the same tape live and
  research see), via research.data.BarSource, instead of yfinance
  consolidated bars. IN training is unchanged (yfinance). Set
  US_TRAINING_SOURCE=yfinance to fall back explicitly; there is no
  silent fallback -- if Alpaca bars cannot be fetched, US training
  aborts loudly rather than training on a different tape unlabelled.
  Alpaca history is not the constraint yfinance was: 5m bars reach
  back 5+ years (research/data.py), so the day window is
  configurable (DAY_TRAIN_DAYS, default 60 to keep this change
  comparable; widening it is a deliberate follow-up, not a side
  effect). Swing daily bars: 5 years, as before. Note Alpaca daily
  bars are unadjusted by default in this codebase's requests, same
  as the live/research paths.
"""

import argparse
import os
import numpy as np
import pandas as pd
import xgboost as xgb
import joblib
import logging
import json
from datetime import datetime, timedelta, timezone
from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score
from sklearn.isotonic import IsotonicRegression

from config import config
from features import FEATURE_COLUMNS, FEATURE_SCHEMA_VERSION
from features import build_features as _shared_build_features
from features import rsi as calculate_rsi  # re-exported for existing callers/tests
from labels import triple_barrier_labels
from ml_cv import purged_kfold_splits

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ACTIVE_MARKET = os.getenv("TRADING_MARKET", "IN").upper()

# Load anchor symbols from config
ANCHOR_SYMBOLS = config.universe.tickers
SYMBOLS = list(ANCHOR_SYMBOLS)

# Load daily targets from sector scanner if available
TARGETS_FILE = os.path.join(os.path.dirname(__file__), "data", f"daily_targets_{ACTIVE_MARKET}.json")
if os.path.exists(TARGETS_FILE):
    try:
        with open(TARGETS_FILE, "r") as f:
            daily_targets = json.load(f)
            # Add new targets, remove ".NS" if present to match config style
            for t in daily_targets:
                clean_t = t.replace(".NS", "")
                if clean_t not in SYMBOLS:
                    SYMBOLS.append(clean_t)
        logger.info(f"Loaded {len(daily_targets)} daily targets. Total training universe: {len(SYMBOLS)}")
    except Exception as e:
        logger.error(f"Failed to load daily targets: {e}")
MODEL_PATH = os.path.join(os.path.dirname(__file__), "data", f"ml_validator_model_{ACTIVE_MARKET}.pkl")

# Label horizons. Day: 36 x 5m bars = 3h, truncated at session close
# (EOD flatten). Swing: 5 daily bars. Embargo for CV = horizon length
# in wall-clock time (see ml_cv.py).
DAY_HORIZON_BARS = 36
SWING_HORIZON_BARS = 5
DAY_EMBARGO = pd.Timedelta(hours=3)
SWING_EMBARGO = pd.Timedelta(days=5)


def label_from_pnl(pnl) -> "int | None":
    """Real trade outcome -> training label, or None when pnl is unknown.

    exit_reason (e.g. "TRAILING_STOP") says nothing about whether a trade
    actually made money -- a trailing stop can still close at a small loss
    on a gap or slippage. Only the real pnl sign is the outcome; this must
    never special-case an exit_reason into an automatic win.
    """
    if pnl is None or (isinstance(pnl, float) and pd.isna(pnl)):
        return None
    return 1 if pnl > 0 else 0


def relative_threshold_floor(base_rate: float, relative_lift: float) -> float:
    """base_rate * (1 + relative_lift) -- see VettingConfig.threshold_relative_lift.

    Not an absolute 0.50: that assumes 50%+ calibrated confidence is
    achievable regardless of how rare the label's positive class is.
    Confirmed 2026-10-07 on the real 30-symbol US anchor universe: with a
    ~26% base rate, every per-symbol threshold collapsed to a flat 0.50
    under an absolute floor, and raising the selection percentile from 85
    to 95 didn't help either -- the live raw-score ceiling (~0.78, from
    1,719 real BUY evaluations, never once reaching 0.80) maps to
    calibrated confidence well under 50%. Gating on relative lift over the
    label's own base rate is achievable where an absolute 50% isn't.
    """
    return base_rate * (1.0 + relative_lift)


def fit_calibrator(oof_probs, oof_labels) -> IsotonicRegression:
    """Map raw predict_proba -> an honest probability, using OUT-OF-FOLD
    predictions only (never the final model's own training data, which
    would just calibrate the model to agree with itself).

    XGBoost's raw predict_proba is a reasonable RANKING but not a true
    probability -- isotonic regression fits the monotonic step function
    that makes "0.60" actually mean "60% of these actually won".
    """
    iso = IsotonicRegression(out_of_bounds="clip")
    iso.fit(oof_probs, oof_labels)
    return iso


def calibration_report(oof_probs, oof_labels, calibrator: IsotonicRegression) -> dict:
    """Brier score before/after calibration -- lower is better, 0.25 is the
    no-skill baseline for a 50/50 base rate. Calibration can only make the
    reported number honest; it cannot manufacture discrimination a model
    doesn't have.
    """
    calibrated = calibrator.transform(oof_probs)
    return {
        "brier_raw": float(brier_score_loss(oof_labels, oof_probs)),
        "brier_calibrated": float(brier_score_loss(oof_labels, calibrated)),
        "n": len(oof_labels),
    }


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """Training features -- features.build_features, the ONE definition
    shared with live (trend_engine/ai_validator) and research.

    Phase 1 (2026-12-17): this used to be a private reimplementation
    whose RSI (simple-mean), VWAP (14-bar typical-price SMA proxy, not
    volume-weighted), ATR% (SMA true range) and MACD/EMA seeding all
    disagreed with the live pandas-ta path, so the model was served
    inputs from a different distribution than it was trained on.
    Session timezone is the market's so VWAP resets on the local
    trading day, exactly as live.
    """
    return _shared_build_features(df, session_tz=config.market.timezone)


def _make_clf(scale_pos_weight: float) -> xgb.XGBClassifier:
    return xgb.XGBClassifier(
        n_estimators=200,
        max_depth=5,
        learning_rate=0.03,
        subsample=0.8,
        colsample_bytree=0.8,
        eval_metric='logloss',
        scale_pos_weight=scale_pos_weight,
        random_state=42,
    )


def _fetch_bars(mode: str) -> dict:
    """{symbol: OHLCV frame} for training, per market/source rules.

    US + Alpaca (default): research.data.BarSource on the shared feed.
    US + US_TRAINING_SOURCE=yfinance, and IN always: yfinance, as before.
    """
    source = os.getenv("US_TRAINING_SOURCE", "alpaca").lower()
    if ACTIVE_MARKET == "US" and source != "yfinance":
        if source != "alpaca":
            logger.warning(f"Unknown US_TRAINING_SOURCE={source!r}; using alpaca.")
        from research.data import BarSource
        bars = BarSource(market="US")
        end = datetime.now(timezone.utc)
        out = {}
        if mode == "swing":
            fetched = bars.daily(SYMBOLS, years=5)
            for sym, df in fetched.items():
                if df is not None and not df.empty:
                    out[sym] = df
        else:
            days = int(os.getenv("DAY_TRAIN_DAYS", "60"))
            start = end - timedelta(days=days)
            for sym in SYMBOLS:
                df = bars.bars_5m(sym, start, end)
                if df is not None and not df.empty:
                    out[sym] = df
                else:
                    logger.warning(f"[DAY] No Alpaca 5m bars for {sym} "
                                   f"(feed={config.alpaca.data_feed})")
        if not out:
            logger.error(
                f"[{mode.upper()}] Alpaca training bars unavailable (feed="
                f"{config.alpaca.data_feed}); aborting rather than silently "
                "training on yfinance. Set US_TRAINING_SOURCE=yfinance to "
                "fall back explicitly.")
        return out

    if ACTIVE_MARKET == "US":
        logger.warning("[%s] US_TRAINING_SOURCE=yfinance: training on "
                       "consolidated Yahoo bars, NOT the live %s feed.",
                       mode.upper(), config.alpaca.data_feed)
    import yfinance as yf
    import time
    out = {}
    for sym in SYMBOLS:
        try:
            yf_sym = sym.strip().upper()
            if ACTIVE_MARKET == "US":
                yf_sym = yf_sym.replace(".", "-")
            elif not yf_sym.endswith(".NS"):
                yf_sym = yf_sym.replace(".", "-") + ".NS"
            end_date = datetime.now()
            if mode == "swing":
                start_date = end_date - timedelta(days=365 * 5)
            else:
                start_date = end_date - timedelta(days=59)
            df = yf.download(yf_sym, start=start_date.strftime('%Y-%m-%d'),
                             end=end_date.strftime('%Y-%m-%d'),
                             interval="1d" if mode == "swing" else "5m",
                             progress=False)
            if df is None or df.empty:
                logger.warning(f"[{mode.upper()}] No historical data found for {yf_sym}")
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            out[sym.strip().upper()] = df
            time.sleep(1.0)  # rate limiting to prevent yfinance bans
        except Exception as e:
            logger.warning(f"[{mode.upper()}] Failed to fetch data for {sym}: {e}")
    return out


def _labelled_frame(mode: str, bars_by_symbol: dict) -> pd.DataFrame:
    """Features + triple-barrier labels for every symbol, pooled.

    Keeps a real `timestamp` column per row. The old code concatenated
    with ignore_index=True and later tried to recover dates from the
    resulting RangeIndex (full_df.index.astype(str).str[:10] -- row
    numbers, not dates), so the continuous-learning trade-outcome
    override below could never match a trade date and silently
    applied zero overrides. Confirmed by reading the code
    2026-12-17; fixed by carrying timestamps explicitly.
    """
    horizon = DAY_HORIZON_BARS if mode == "day" else SWING_HORIZON_BARS
    frames = []
    for sym, df in bars_by_symbol.items():
        df_features = build_features(df)
        labels = triple_barrier_labels(
            df_features, config.risk, horizon_bars=horizon,
            session_tz=config.market.timezone,
            same_session_only=(mode == "day"),
        )
        df_features["target"] = labels["label"]
        df_features["outcome"] = labels["outcome"]
        df_features["label_end"] = labels["label_end"]
        df_features["timestamp"] = df_features.index
        df_features["symbol"] = sym.strip().upper()
        frames.append(df_features)
        logger.info(f"[{mode.upper()}] {sym}: {len(df_features)} rows, "
                    f"outcomes={labels['outcome'].value_counts(dropna=False).to_dict()}")
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def cl_target_overrides_enabled() -> bool:
    """Whether trade-outcome target overrides may relabel training rows.

    Default OFF (Phase 2, 2026-12-17): _apply_trade_outcome_overrides
    matches trades by (symbol, calendar date) only, so every bar of a
    traded symbol-day -- before entry and after exit -- is relabelled
    by that day's gross P&L sign (4,209 row-assignments from 197 trades
    in the 2026-12-17 US retrain), imposed on both the day label and
    the 5-day swing label, before base rate / AUC / calibration /
    thresholds are computed. That distorts every downstream metric in
    an unknown direction, with selection bias toward days/symbols the
    old policy traded. The override code path is kept intact for a
    possible future entry-bar / net-P&L redesign; set
    CL_TARGET_OVERRIDES_ENABLED=true to re-enable the current coarse
    behaviour explicitly.
    """
    return str(os.getenv("CL_TARGET_OVERRIDES_ENABLED", "false")).strip().lower() in (
        "true", "1", "yes", "on",
    )



def _apply_trade_outcome_overrides(full_df: pd.DataFrame, mode: str) -> pd.DataFrame:
    """Override labels with real trade outcomes where a trade exists.

    A row matches a trade on (symbol, calendar date in market tz).
    Every row of that symbol-day is overridden, as before -- coarse,
    but now it at least matches: see _labelled_frame for the
    RangeIndex bug that made this a permanent no-op.
    """
    if not cl_target_overrides_enabled():
        logger.warning(
            f"[{mode.upper()}] Continuous-learning target overrides DISABLED "
            "(CL_TARGET_OVERRIDES_ENABLED not true): training labels are the "
            "clean triple-barrier labels; base rate/AUC/calibration/thresholds "
            "are computed without trade-outcome relabelling.")
        return full_df
    db_path = os.path.join(os.path.dirname(__file__), "data", f"trading_{ACTIVE_MARKET}.db")
    if not os.path.exists(db_path) or full_df.empty:
        return full_df
    try:
        import sqlite3
        conn = sqlite3.connect(db_path)
        trades_df = pd.read_sql_query(
            "SELECT symbol, pnl, exit_reason, date, time FROM trades "
            "WHERE action='BUY' AND exit_reason IS NOT NULL", conn)
        conn.close()
        if trades_df.empty:
            return full_df
        logger.info(f"[{mode.upper()}] Loaded {len(trades_df)} historical trades for continuous learning.")
        ts = pd.DatetimeIndex(pd.to_datetime(full_df["timestamp"]))
        if ts.tz is not None:
            ts = ts.tz_convert(config.market.timezone)
        full_df = full_df.copy()
        full_df["date_str"] = ts.strftime("%Y-%m-%d")
        overrides = 0
        for _, trade in trades_df.iterrows():
            is_win = label_from_pnl(trade['pnl'])
            if is_win is None:
                continue
            sym = str(trade['symbol']).replace('.NS', '')
            mask = (full_df['symbol'] == sym) & (full_df['date_str'] == str(trade['date']))
            if mask.any():
                full_df.loc[mask, 'target'] = is_win
                overrides += int(mask.sum())
        logger.warning(f"[{mode.upper()}] CL_TARGET_OVERRIDES_ENABLED=true: applied {overrides} continuous learning "
                    "target overrides based on real trades.")
        return full_df.drop(columns=['date_str'])
    except Exception as e:
        logger.error(f"[{mode.upper()}] Failed to apply continuous learning from trades DB: {e}")
        return full_df


def train_on_frame(full_df: pd.DataFrame, mode: str) -> tuple[dict, dict]:
    """Train one model on a labelled frame; return (bundle, metrics).

    Split out from _train_single_model so tests can smoke-train on
    synthetic data without network or disk. Raises ValueError on
    unusable data -- callers decide whether that aborts the run.
    """
    embargo = DAY_EMBARGO if mode == "day" else SWING_EMBARGO
    df = full_df.dropna(subset=['target', 'label_end'] + FEATURE_COLUMNS).copy()
    if len(df) < 100:
        raise ValueError(f"only {len(df)} labelled rows; refusing to train")
    y = df['target'].astype(int)
    if y.nunique() < 2:
        raise ValueError("single-class labels; refusing to train")
    X = df[FEATURE_COLUMNS]

    scale_pos_weight = len(y[y == 0]) / max(len(y[y == 1]), 1)
    logger.info(f"[{mode.upper()}] Training XGBoost on {len(X)} samples with "
                f"{len(FEATURE_COLUMNS)} features (schema v{FEATURE_SCHEMA_VERSION}); "
                f"class balance {int((y == 1).sum())} positive / "
                f"{int((y == 0).sum())} negative "
                f"(scale_pos_weight={scale_pos_weight:.2f})")

    # Purged, embargoed, time-ordered CV (ml_cv.py). OOF predictions
    # are the honest basis for calibration, thresholds and metrics.
    oof_probs = np.full(len(df), np.nan)
    fold_of = np.full(len(df), -1, dtype=int)
    fold_metrics = []
    splits = list(purged_kfold_splits(df["timestamp"], df["label_end"],
                                      n_splits=5, embargo=embargo))
    for fold, (train_idx, test_idx) in enumerate(splits):
        if len(train_idx) == 0 or len(test_idx) == 0:
            logger.warning(f"[{mode.upper()}] Fold {fold + 1}: empty split, skipped")
            continue
        clf_fold = _make_clf(scale_pos_weight)
        clf_fold.fit(X.iloc[train_idx], y.iloc[train_idx])
        probs = clf_fold.predict_proba(X.iloc[test_idx])[:, 1]
        oof_probs[test_idx] = probs
        fold_of[test_idx] = fold
        y_test = y.iloc[test_idx].to_numpy()
        fold_metrics.append({
            "fold": fold + 1,
            "n_train": int(len(train_idx)),
            "n_test": int(len(test_idx)),
            "test_start": str(df["timestamp"].iloc[test_idx].min()),
            "test_end": str(df["timestamp"].iloc[test_idx].max()),
            "accuracy": float(accuracy_score(y_test, (probs >= 0.5).astype(int))),
            "auc": (float(roc_auc_score(y_test, probs))
                    if len(np.unique(y_test)) == 2 else None),
            "brier_raw": float(brier_score_loss(y_test, probs)),
        })
        logger.info(f"[{mode.upper()}] Fold {fold + 1}: n_test={len(test_idx)} "
                    f"acc={fold_metrics[-1]['accuracy']:.3f} "
                    f"AUC={fold_metrics[-1]['auc']} "
                    f"Brier={fold_metrics[-1]['brier_raw']:.4f}")

    scored = ~np.isnan(oof_probs)
    if scored.sum() < 100 or len(np.unique(y.to_numpy()[scored])) < 2:
        raise ValueError("insufficient out-of-fold predictions to calibrate")

    # Per-fold calibrated Brier with leave-one-fold-out calibrators, so
    # no fold is scored by a curve fit on its own rows.
    for fm in fold_metrics:
        fold = fm["fold"] - 1
        other = scored & (fold_of != fold)
        this = scored & (fold_of == fold)
        if other.sum() and this.sum() and len(np.unique(y.to_numpy()[other])) == 2:
            lofo = fit_calibrator(oof_probs[other], y.to_numpy()[other])
            fm["brier_calibrated"] = float(
                brier_score_loss(y.to_numpy()[this], lofo.transform(oof_probs[this])))
        else:
            fm["brier_calibrated"] = None

    calibrator = fit_calibrator(oof_probs[scored], y.to_numpy()[scored])
    cal_report = calibration_report(oof_probs[scored], y.to_numpy()[scored], calibrator)
    pooled_auc = float(roc_auc_score(y.to_numpy()[scored], oof_probs[scored]))
    logger.info(
        f"[{mode.upper()}] Purged-CV pooled OOF (n={cal_report['n']}): "
        f"AUC={pooled_auc:.3f} Brier raw={cal_report['brier_raw']:.4f} -> "
        f"calibrated={cal_report['brier_calibrated']:.4f}")
    if pooled_auc < 0.52:
        logger.warning(f"[{mode.upper()}] WARNING: OOF AUC {pooled_auc:.3f} is "
                       "barely above random chance (0.5) -- calibration makes "
                       "the number honest, it does not create edge.")
    if cal_report["brier_calibrated"] > cal_report["brier_raw"]:
        logger.warning(f"[{mode.upper()}] Calibration made Brier WORSE "
                       f"({cal_report['brier_raw']:.4f} -> "
                       f"{cal_report['brier_calibrated']:.4f}).")

    clf = _make_clf(scale_pos_weight)
    clf.fit(X, y)

    metrics = {
        "mode": mode,
        "market": ACTIVE_MARKET,
        "schema_version": FEATURE_SCHEMA_VERSION,
        "feature_columns": FEATURE_COLUMNS,
        "label": "triple_barrier",
        "horizon_bars": DAY_HORIZON_BARS if mode == "day" else SWING_HORIZON_BARS,
        "embargo": str(embargo),
        "n_samples": int(len(df)),
        "base_rate": float(y.mean()),
        "outcome_mix": (df["outcome"].value_counts(dropna=False)
                        .rename_axis("outcome").reset_index()
                        .assign(count=lambda d: d["count"].astype(int))
                        .set_index("outcome")["count"].to_dict()
                        if "outcome" in df else {}),
        "folds": fold_metrics,
        "pooled_oof": {
            "n": cal_report["n"],
            "auc": pooled_auc,
            "brier_raw": cal_report["brier_raw"],
            "brier_calibrated": cal_report["brier_calibrated"],
        },
        "trained_at": datetime.now(timezone.utc).isoformat(),
    }
    bundle = {
        "model": clf,
        "calibrator": calibrator,
        "feature_columns": FEATURE_COLUMNS,
        "schema_version": FEATURE_SCHEMA_VERSION,
        "mode": mode,
        "market": ACTIVE_MARKET,
        "trained_at": metrics["trained_at"],
        "metrics": metrics,
    }
    # Stash OOF for threshold derivation without polluting the bundle.
    metrics["_oof"] = {
        "probs": oof_probs, "scored": scored,
        "symbols": df["symbol"].to_numpy(), "index": df.index.to_numpy(),
    }
    return bundle, metrics


def _save_bundle_and_thresholds(bundle: dict, metrics: dict, mode: str) -> None:
    data_dir = os.path.join(os.path.dirname(__file__), "data")
    os.makedirs(data_dir, exist_ok=True)
    model_path = os.path.join(data_dir, f"ml_validator_model_{ACTIVE_MARKET}_{mode}.pkl")

    oof = metrics.pop("_oof")
    # Atomic write: the trader may reload this file at any moment.
    joblib.dump(bundle, model_path + ".tmp")
    os.replace(model_path + ".tmp", model_path)
    logger.info(f"[{mode.upper()}] Model bundle (schema v{FEATURE_SCHEMA_VERSION}) "
                f"saved to {model_path}")

    metrics_path = os.path.join(data_dir, f"ml_metrics_{ACTIVE_MARKET}_{mode}.json")
    with open(metrics_path + ".tmp", 'w') as f:
        json.dump(metrics, f, indent=2, default=str)
    os.replace(metrics_path + ".tmp", metrics_path)
    logger.info(f"[{mode.upper()}] Training metrics saved to {metrics_path}")

    # Dynamic per-symbol thresholds from calibrated OOF predictions.
    # Purged time-ordered folds cover every symbol in every window, so
    # pooling is no longer a workaround for symbol-block folds -- it is
    # simply all the honest predictions there are.
    calibrator = bundle["calibrator"]
    clf = bundle["model"]
    scored = oof["scored"]
    test_df = pd.DataFrame({
        'symbol': oof["symbols"][scored],
        'pred_prob': calibrator.transform(oof["probs"][scored]),
    })
    pctile = config.vetting.dynamic_threshold_pctile
    base_rate = metrics["base_rate"]
    floor = relative_threshold_floor(base_rate, config.vetting.threshold_relative_lift)
    logger.info(f"[{mode.upper()}] Label base rate={base_rate:.4f} -> relative "
                f"threshold floor={floor:.4f} (vs the old flat 0.50)")

    thresholds, all_thresholds = {}, []
    for sym in sorted(set(oof["symbols"])):
        sym_test = test_df[test_df['symbol'] == sym]
        if len(sym_test) >= 10:
            thresh = np.percentile(sym_test['pred_prob'], pctile)
        else:
            # Insufficient OOF rows: use the relative floor rather than
            # full-data (in-sample, optimistic) scores as the old code did.
            logger.warning(f"[{mode.upper()}] {sym}: only {len(sym_test)} OOF rows; "
                           "threshold set to the relative floor.")
            thresh = floor
        thresh = float(np.clip(thresh, floor, 0.95))
        clean_sym = sym.replace('.NS', '') if ACTIVE_MARKET == "IN" else sym
        thresholds[clean_sym] = thresh
        all_thresholds.append(thresh)

    thresholds["_FLOOR_"] = float(floor)
    thresholds["_GLOBAL_"] = float(np.percentile(all_thresholds, 75))
    logger.info(f"[{mode.upper()}] Global fallback threshold: {thresholds['_GLOBAL_']:.4f}; "
                f"per-symbol range {min(all_thresholds):.4f} - {max(all_thresholds):.4f}")
    thresholds_path = os.path.join(data_dir, f"ml_thresholds_{ACTIVE_MARKET}_{mode}.json")
    with open(thresholds_path + ".tmp", 'w') as f:
        json.dump(thresholds, f, indent=4)
    os.replace(thresholds_path + ".tmp", thresholds_path)
    logger.info(f"[{mode.upper()}] Saved dynamic thresholds to {thresholds_path}")

    importances = dict(zip(FEATURE_COLUMNS, clf.feature_importances_))
    logger.info(f"[{mode.upper()}] Feature importances:")
    for feat, imp in sorted(importances.items(), key=lambda x: x[1], reverse=True):
        logger.info(f"  {feat}: {imp:.4f}")


def _train_single_model(mode: str) -> bool:
    logger.info(f"[{mode.upper()}] Fetching historical data...")
    bars = _fetch_bars(mode)
    if not bars:
        logger.error(f"[{mode.upper()}] No data fetched. Aborting training.")
        return False
    full_df = _labelled_frame(mode, bars)
    if full_df.empty:
        logger.error(f"[{mode.upper()}] No labelled rows. Aborting training.")
        return False
    full_df = _apply_trade_outcome_overrides(full_df, mode)
    try:
        bundle, metrics = train_on_frame(full_df, mode)
    except ValueError as e:
        logger.error(f"[{mode.upper()}] Training aborted: {e}")
        return False
    _save_bundle_and_thresholds(bundle, metrics, mode)
    return True


def train_model(modes=("swing", "day")) -> bool:
    logger.info("Starting Dual-Model Training Process...")
    results = {mode: _train_single_model(mode) for mode in modes}
    return all(results.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[3])
    parser.add_argument("--mode", choices=["day", "swing", "both"], default="both",
                        help="which model(s) to retrain (default: both)")
    args = parser.parse_args()
    modes = ("swing", "day") if args.mode == "both" else (args.mode,)
    ok = train_model(modes)
    raise SystemExit(0 if ok else 1)
