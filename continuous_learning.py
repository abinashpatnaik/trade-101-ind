"""
continuous_learning.py
======================
Handles the online learning aspect of the ML Validator.
Logs daily features and periodically
retrains the XGBoost model so it learns from new market regimes.

This is specifically the SWING model's continuous learner: the target is
the swing triple-barrier outcome over 5 daily bars (labels.py), matching
ml_trainer.py's swing label exactly. It must save to (and the logged
features must come from) the swing side — this used to write to a bare
``ml_validator_model_{MARKET}.pkl`` that ai_validator.py never loads (it
only loads the ``_day``/``_swing`` suffixed files), so every EOD retrain
here silently had zero effect on live trading.

Phase 1 chunk 2 (2026-12-17): the EOD retrain used to dump a BARE
classifier over the swing bundle, silently discarding the isotonic
calibrator ml_trainer had fit -- every EOD, live confidence reverted to
uncalibrated raw scores until the next full retrain. It now saves a
full bundle (model + calibrator fit on purged-CV out-of-fold
predictions + feature-schema stamp), and if it cannot produce a
calibrated bundle it REFUSES to overwrite an existing calibrated one.
"""

import os
import logging
import pandas as pd
import numpy as np
import yfinance as yf
from datetime import datetime, timedelta
import joblib
import xgboost as xgb

from config import config
from features import FEATURE_COLUMNS, FEATURE_SCHEMA_VERSION
from labels import triple_barrier_labels
from ml_cv import purged_kfold_splits

logger = logging.getLogger(__name__)

ACTIVE_MARKET = os.getenv("TRADING_MARKET", "IN").upper()

def encode_categorical_features(df: pd.DataFrame) -> pd.DataFrame:
    """Map string trend-signal columns to the numeric encoding XGBoost needs.

    log_daily_features() stores TrendSignal's human-readable strings
    ('bullish'/'bearish'/'neutral', 'above'/'below') directly into the CSV
    -- this is exactly what crashed retrain_model_if_needed() every single
    trading day (XGBoost requires int/float/bool/category dtypes, not str).
    Idempotent: a column that's already numeric passes through unchanged,
    so this is safe to apply even once newly-logged rows stop being strings.
    """
    df = df.copy()
    macd_ema_map = {"bullish": 1, "bearish": -1, "neutral": 0}
    vwap_map = {"above": 1, "below": -1}
    for col, mapping in (
        ("macd_signal", macd_ema_map),
        ("ema_signal", macd_ema_map),
        ("vwap_signal", vwap_map),
    ):
        # Not `dtype == object`: pandas 2.x/3.x's CSV reader defaults string
        # columns to its own StringDtype, not plain object -- checking for
        # "not already numeric" instead of one specific non-numeric dtype
        # is what actually catches both.
        if col in df.columns and not pd.api.types.is_numeric_dtype(df[col]):
            df[col] = df[col].map(mapping).fillna(0).astype(float)
    return df


class ContinuousLearning:
    def __init__(self):
        self._in_docker = os.environ.get("TRADES_CSV_PATH") is not None or os.path.exists("/.dockerenv")
        active_market = os.getenv("TRADING_MARKET", "IN").upper()
        
        features_filename = f"training_features_{active_market}.csv"
        # Suffixed to match ai_validator._get_model_path("swing") -- this
        # pipeline retrains the swing model specifically (see module docstring).
        model_filename = f"ml_validator_model_{active_market}_swing.pkl"
        
        self.features_log_path = f"/app/data/{features_filename}" if self._in_docker else f"data/{features_filename}"
        self.model_path = f"/app/data/{model_filename}" if self._in_docker else f"data/{model_filename}"
        
        # We also look in the current directory if it's not found in data/ (e.g. testing)
        local_fallback = os.path.join(os.path.dirname(__file__), "data", features_filename)
        if not self._in_docker and not os.path.exists(self.features_log_path) and os.path.exists(local_fallback):
            self.features_log_path = local_fallback
            
        os.makedirs(os.path.dirname(self.features_log_path), exist_ok=True)

    def log_daily_features(self, symbol: str, trend_signal, sentiment_score: float, predicted_prob: float = 0.0):
        """
        Appends the day's features to the CSV. The 'target' is left empty 
        and filled in later by the retrain script after 5 days have passed.
        """
        # Log the exact shared feature vector (features.py) when the
        # signal carries one, so EOD retraining rows match training/
        # live definitions bit-for-bit. sentiment_score is not logged:
        # it left the feature schema in v2 (constant in training).
        # The sentiment_score argument stays for call-site compatibility.
        ml = getattr(trend_signal, "ml_features", None) or {}
        new_row = {
            "date": datetime.utcnow().strftime('%Y-%m-%d'),
            "symbol": symbol,
            "rsi": ml.get("rsi", trend_signal.rsi),
            "rsi_slope": ml.get("rsi_slope", trend_signal.rsi_slope),
            "macd_signal": ml.get("macd_signal", trend_signal.macd_signal),
            "ema_signal": ml.get("ema_signal", trend_signal.ema_signal),
            "vwap_signal": ml.get("vwap_signal", trend_signal.vwap_signal),
            "adx": ml.get("adx", trend_signal.adx),
            "atr_pct": ml.get("atr_pct", trend_signal.atr_pct),
            "volume_ratio": ml.get("volume_ratio", trend_signal.volume_ratio),
            "bb_position": ml.get("bb_position", trend_signal.bb_position),
            "price_vs_sma50": ml.get("price_vs_sma50", trend_signal.price_vs_sma50),
            "predicted_prob": predicted_prob,
            "target": None  # Unknown until 5 days pass
        }
        
        df_new = pd.DataFrame([new_row])
        
        if os.path.exists(self.features_log_path):
            df = pd.read_csv(self.features_log_path)
            # Avoid duplicate logs for the same day/symbol
            if not ((df['date'] == new_row['date']) & (df['symbol'] == new_row['symbol'])).any():
                df = pd.concat([df, df_new], ignore_index=True)
                df.to_csv(self.features_log_path, index=False)
        else:
            df_new.to_csv(self.features_log_path, index=False)

    def retrain_model_if_needed(self):
        """
        Fills in missing targets using recent price data and retrains the model 
        if enough new data has accumulated.
        """
        if not os.path.exists(self.features_log_path):
            return

        logger.info("Checking for continuous learning updates...")
        df = pd.read_csv(self.features_log_path)
        
        unlabeled = df[df['target'].isna()]
        if unlabeled.empty:
            logger.info("No unlabeled rows to process.")
            return

        symbols = unlabeled['symbol'].unique()
        end_date = datetime.now()
        start_date = end_date - timedelta(days=30)
        
        updated_count = 0
        for sym in symbols:
            try:
                # Fetch recent prices to see if 5 days have passed for unlabeled rows
                yf_sym = sym.strip().upper()
                if ACTIVE_MARKET == "US":
                    yf_sym = yf_sym.replace(".", "-")
                elif not yf_sym.endswith(".NS"):
                    yf_sym = yf_sym.replace(".", "-") + ".NS"
                    
                ticker = yf.Ticker(yf_sym)
                hist = ticker.history(start=start_date.strftime('%Y-%m-%d'), end=end_date.strftime('%Y-%m-%d'))
                if hist.empty:
                    continue
                
                # Align dates
                hist.index = hist.index.strftime('%Y-%m-%d')
                
                # Triple-barrier outcome over the next 5 daily bars --
                # the same label ml_trainer's swing model trains on.
                # ATR for the lower barrier comes from the logged
                # atr_pct (atr = atr_pct/100 * close at log time).
                hist = hist.copy()
                hist["atr"] = 0.0
                mask = (df['symbol'] == sym) & (df['target'].isna())
                for idx, row in df[mask].iterrows():
                    date_str = row['date']
                    if date_str in hist.index:
                        loc = hist.index.get_loc(date_str)
                        if loc + 5 < len(hist):
                            close = float(hist.iloc[loc]['Close'])
                            hist.loc[hist.index[loc], "atr"] = (
                                float(row.get("atr_pct", 0.0) or 0.0) / 100.0 * close)
                            labelled = triple_barrier_labels(
                                hist, config.risk, horizon_bars=5,
                                session_tz=config.market.timezone,
                                same_session_only=False)
                            lab = labelled["label"].iloc[loc]
                            if pd.notna(lab):
                                df.at[idx, 'target'] = lab
                                updated_count += 1
            except Exception as e:
                logger.warning(f"Failed to fetch update data for {sym}: {e}")

        if updated_count > 0:
            df.to_csv(self.features_log_path, index=False)
            logger.info(f"Updated {updated_count} rows with actual market outcomes.")
            
            # Retrain model
            labeled_df = df.dropna(subset=['target'])
            if len(labeled_df) > 200:  # Raised from 50 — need sufficient data for meaningful retraining
                self._retrain_and_save(labeled_df)

    def _existing_bundle_is_calibrated(self) -> bool:
        try:
            if os.path.exists(self.model_path):
                loaded = joblib.load(self.model_path)
                return isinstance(loaded, dict) and loaded.get("calibrator") is not None
        except Exception:
            pass
        return False

    def _retrain_and_save(self, labeled_df: pd.DataFrame) -> bool:
        """Retrain the swing model and save a full calibrated bundle.

        Returns False (writing nothing) when a calibrated bundle
        cannot be produced and the existing bundle is calibrated --
        overwriting it with a bare classifier is exactly the bug this
        replaces. Calibration uses purged-CV out-of-fold predictions
        (5-day embargo = the swing label horizon); logged rows carry
        only a date, so label_end is date + 5 calendar days as the
        purge approximation (conservative: weekends stretch it).
        """
        features = [f for f in FEATURE_COLUMNS if f in labeled_df.columns]
        if features != FEATURE_COLUMNS:
            logger.error(
                "EOD retrain aborted: logged features %s do not match live "
                "schema v%s %s -- refusing to train a mismatched model.",
                features, FEATURE_SCHEMA_VERSION, FEATURE_COLUMNS)
            return False
        X = encode_categorical_features(labeled_df[features])
        y = labeled_df['target'].astype(int)
        if y.nunique() < 2:
            logger.warning("EOD retrain skipped: single-class labels.")
            return False

        def make_clf():
            return xgb.XGBClassifier(
                n_estimators=200, max_depth=5, learning_rate=0.03,
                subsample=0.8, colsample_bytree=0.8,
                eval_metric='logloss', random_state=42)

        timestamps = pd.to_datetime(labeled_df['date'])
        label_ends = timestamps + pd.Timedelta(days=5)
        oof = np.full(len(labeled_df), np.nan)
        for train_idx, test_idx in purged_kfold_splits(
                timestamps, label_ends, n_splits=5,
                embargo=pd.Timedelta(days=5)):
            if len(train_idx) == 0 or len(test_idx) == 0:
                continue
            if y.iloc[train_idx].nunique() < 2:
                continue
            fold_clf = make_clf()
            fold_clf.fit(X.iloc[train_idx], y.iloc[train_idx])
            oof[test_idx] = fold_clf.predict_proba(X.iloc[test_idx])[:, 1]

        scored = ~np.isnan(oof)
        calibrator = None
        if scored.sum() >= 50 and len(np.unique(y.to_numpy()[scored])) == 2:
            from ml_trainer import fit_calibrator, calibration_report
            calibrator = fit_calibrator(oof[scored], y.to_numpy()[scored])
            report = calibration_report(oof[scored], y.to_numpy()[scored], calibrator)
            logger.info(
                "EOD retrain calibration (n=%d OOF): Brier raw=%.4f -> "
                "calibrated=%.4f", report["n"], report["brier_raw"],
                report["brier_calibrated"])

        if calibrator is None and self._existing_bundle_is_calibrated():
            logger.error(
                "EOD retrain REFUSED: could not fit a calibrator (%d OOF "
                "rows) and the existing swing bundle is calibrated -- "
                "keeping it rather than overwriting with an uncalibrated "
                "model.", int(scored.sum()))
            return False

        logger.info("Retraining XGBoost model on aggregated dataset "
                    "(%d samples, %d features)...", len(X), len(features))
        clf = make_clf()
        clf.fit(X, y)
        bundle = {
            "model": clf,
            "calibrator": calibrator,
            "feature_columns": FEATURE_COLUMNS,
            "schema_version": FEATURE_SCHEMA_VERSION,
            "mode": "swing",
            "market": ACTIVE_MARKET,
            "trained_at": datetime.utcnow().isoformat() + "Z",
            "source": "continuous_learning_eod",
        }
        # Atomic write: the trader may reload this file at any moment
        joblib.dump(bundle, self.model_path + ".tmp")
        os.replace(self.model_path + ".tmp", self.model_path)
        logger.info(f"Model successfully retrained and saved to {self.model_path} "
                    f"(calibrated={calibrator is not None}, "
                    f"schema v{FEATURE_SCHEMA_VERSION})")
        return True
