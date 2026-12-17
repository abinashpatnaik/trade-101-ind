"""
ai_validator.py
================
Provides an ML assurance layer to validate trading decisions using a local
XGBoost model, replacing the legacy Gemini LLM dependency.
"""

import logging
import os
import joblib
import pandas as pd
from datetime import datetime

from config import config
from decision_engine import Decision
from features import FEATURE_COLUMNS, FEATURE_SCHEMA_VERSION
from trend_engine import TrendSignal
from db import TradingDB

logger = logging.getLogger(__name__)

class AIValidator:
    def __init__(self):
        self.enabled = config.ai.enabled
        self.validate_sells = config.ai.validate_sells
        
        self._in_docker = os.environ.get("TRADES_CSV_PATH") is not None or os.path.exists("/.dockerenv")
        self.active_market = os.getenv("TRADING_MARKET", "IN").upper()
        
        self.model_day = None
        self.model_swing = None
        # Isotonic calibrator fit on out-of-fold predictions (ml_trainer.py's
        # fit_calibrator), or None for an older pickle saved before
        # calibration existed -- get_ml_confidence() falls back to the raw
        # score in that case rather than failing.
        self.calibrator_day = None
        self.calibrator_swing = None
        self._db = TradingDB()
        if self.enabled:
            self._load_models()

    def _get_model_path(self, mode: str) -> str:
        model_filename = f"ml_validator_model_{self.active_market}_{mode}.pkl"
        model_path = f"/app/data/{model_filename}" if self._in_docker else f"data/{model_filename}"
        if not os.path.exists(model_path):
            local_fallback = os.path.join(os.path.dirname(__file__), "data", model_filename)
            if os.path.exists(local_fallback):
                model_path = local_fallback
        return model_path

    def _load_models(self):
        self.model_day, self.calibrator_day = self._load_single_model("day")
        self.model_swing, self.calibrator_swing = self._load_single_model("swing")
        if self.model_day is None and self.model_swing is None:
            self.enabled = False

    def _load_single_model(self, mode: str):
        """Returns (model, calibrator), or (None, None) when no usable model.

        Feature-schema guard (Phase 1 chunk 2): a bundle whose stamped
        feature_columns / schema_version does not match the live
        FEATURE_COLUMNS is REFUSED, loudly. Serving it anyway would feed
        misaligned inputs to the trees (the pre-chunk-2 behaviour
        silently reordered columns to model.feature_names_in_ and would
        have happily served an 11-feature sentiment-era model a
        10-feature vector padded by column name). Refusal returns
        confidence 0.0, which under FAIL_CLOSED_ENTRIES blocks new
        entries (exits stay live) until a retrain publishes a matching
        bundle -- the trainer agent retrains daily pre-open, or run
        `python -m ml_trainer` manually. A bare pre-bundle classifier
        is checked against its feature_names_in_ the same way; it only
        loads if its schema already matches, uncalibrated.
        """
        path = self._get_model_path(mode)
        try:
            if not os.path.exists(path):
                logger.warning(f"{mode.upper()} ML Validator model not found at {path}. Please run ml_trainer.py first.")
                return None, None
            loaded = joblib.load(path)
            if isinstance(loaded, dict) and "model" in loaded:
                model, calibrator = loaded["model"], loaded.get("calibrator")
                bundle_columns = loaded.get("feature_columns")
                bundle_version = loaded.get("schema_version")
            else:
                model, calibrator = loaded, None
                bundle_columns = list(getattr(model, "feature_names_in_", []) or [])
                bundle_version = None
                logger.warning(
                    f"{mode.upper()} ML Validator model at {path} is a pre-bundle "
                    "pickle (bare classifier) -- confidence will be uncalibrated "
                    "until the next retrain."
                )
            if bundle_columns != FEATURE_COLUMNS or (
                bundle_version is not None
                and bundle_version != FEATURE_SCHEMA_VERSION
            ):
                logger.error(
                    "SCHEMA MISMATCH: refusing to serve %s model at %s -- bundle "
                    "schema v%s features %s != live schema v%s features %s. "
                    "ML confidence unavailable; with FAIL_CLOSED_ENTRIES on, "
                    "new entries are BLOCKED until a retrain on the current "
                    "schema publishes (trainer agent pre-open, or "
                    "`python -m ml_trainer`).",
                    mode.upper(), path, bundle_version, bundle_columns,
                    FEATURE_SCHEMA_VERSION, FEATURE_COLUMNS,
                )
                return None, None
            logger.info(f"Successfully loaded {mode.upper()} ML Validator model from {path}")
            return model, calibrator
        except Exception as e:
            logger.error(f"Failed to load {mode.upper()} ML Validator model: {e}")
            return None, None

    def reload_model(self):
        """Reloads the ML models from disk (e.g., after automated retraining)."""
        logger.info("Reloading ML Validator models...")
        self.enabled = config.ai.enabled
        if self.enabled:
            self._load_models()

    def _save_log(self, symbol: str, action: str, approved: bool, reason: str):
        try:
            self._db.insert_ml_validation(
                timestamp=datetime.utcnow().isoformat() + "Z",
                symbol=symbol,
                action=action,
                approved=approved,
                reason=reason,
            )
        except Exception as e:
            logger.error("Failed to write ML validation log to DB: %s", e)

    def get_ml_confidence(self, trend_signal: TrendSignal, sentiment_score: float, mode: str = "day") -> float:
        """
        Returns the CALIBRATED probability of success (0.0 to 1.0) from the
        specified ML model (day or swing) -- the raw model score passed
        through its isotonic calibrator (fit on out-of-fold predictions in
        ml_trainer.py), so "60%" means 60% actually won historically rather
        than an arbitrary tree-ensemble score. Falls back to the raw score
        for a pre-calibration pickle with no calibrator attached.
        """
        model = self.model_day if mode == "day" else self.model_swing
        calibrator = self.calibrator_day if mode == "day" else self.calibrator_swing
        if not self.enabled or model is None:
            return 0.0

        try:
            # Prefer the exact shared feature vector TrendEngine computed
            # via features.py -- bit-identical to a training row on the
            # same bars. The label-mapping fallback exists only for
            # hand-constructed TrendSignals (tests).
            #
            # sentiment_score is NOT a model input (dropped in schema
            # v2 -- it was constant in training). The argument stays
            # for call-site compatibility; sentiment still feeds
            # decision_engine's combined score separately.
            if getattr(trend_signal, "ml_features", None):
                row = {col: trend_signal.ml_features[col]
                       for col in FEATURE_COLUMNS}
            else:
                macd_val = 1 if trend_signal.macd_signal == "bullish" else (-1 if trend_signal.macd_signal == "bearish" else 0)
                ema_val = 1 if trend_signal.ema_signal == "bullish" else (-1 if trend_signal.ema_signal == "bearish" else 0)
                vwap_val = 1 if trend_signal.vwap_signal == "above" else (-1 if trend_signal.vwap_signal == "below" else 0)
                row = {
                    'rsi': trend_signal.rsi,
                    'rsi_slope': trend_signal.rsi_slope,
                    'macd_signal': macd_val,
                    'ema_signal': ema_val,
                    'vwap_signal': vwap_val,
                    'adx': trend_signal.adx,
                    'atr_pct': trend_signal.atr_pct,
                    'volume_ratio': trend_signal.volume_ratio,
                    'bb_position': trend_signal.bb_position,
                    'price_vs_sma50': trend_signal.price_vs_sma50,
                }
            # Exact live schema, exact order. No silent reordering to
            # the model's expected columns: _load_single_model already
            # refused any bundle whose schema differs, so a mismatch
            # here means the in-memory model was swapped -- fail loud
            # (confidence 0 -> fail-closed) rather than misalign.
            features = pd.DataFrame([row], columns=FEATURE_COLUMNS)
            expected = list(getattr(model, 'feature_names_in_', FEATURE_COLUMNS))
            if expected != FEATURE_COLUMNS:
                logger.error(
                    "SCHEMA MISMATCH at serve time (%s): model expects %s, "
                    "live schema v%s is %s -- returning no confidence.",
                    mode, expected, FEATURE_SCHEMA_VERSION, FEATURE_COLUMNS,
                )
                return 0.0

            prob_success = model.predict_proba(features)[0][1]
            if calibrator is not None:
                prob_success = calibrator.transform([prob_success])[0]
            return float(prob_success)
        except Exception as e:
            logger.error(f"Failed to calculate {mode} ML confidence: {e}")
            return 0.0

    def validate_decision(
        self,
        symbol: str,
        trend_signal_day: TrendSignal,
        trend_signal_swing: TrendSignal,
        sentiment_score: float,
        decision: Decision,
        buy_threshold: float = 0.60,
        record_log: bool = True,
    ) -> Decision:
        """
        Validates a trading decision. Uses 'day' model for BUYs, 'swing' model for SELLs.

        buy_threshold:
            The bar a BUY's day-confidence must clear. Pass the caller's own
            decision_engine.get_ml_buy_threshold(symbol, is_swing=False) so
            this re-check uses the SAME calibrated, per-symbol threshold that
            decided decision.action in the first place -- a hardcoded 0.60
            here used to override an already-correct per-symbol decision
            with an unrelated flat number (e.g. a symbol whose own threshold
            was 0.55 could pass decision_engine's gate and still get killed
            here at 0.60 for no symbol-specific reason). Defaults to the old
            0.60 only for callers that don't have a decision_engine handy.
        """
        mode = "day" if decision.action == "BUY" else "swing"
        model = self.model_day if mode == "day" else self.model_swing
        trend_signal = trend_signal_day if mode == "day" else trend_signal_swing
        
        if not self.enabled or model is None:
            return decision
            
        if decision.action == "HOLD":
            try:
                prob_day = self.get_ml_confidence(trend_signal_day, sentiment_score, mode="day")
                prob_swing = self.get_ml_confidence(trend_signal_swing, sentiment_score, mode="swing")
                decision.ml_confidence = prob_day
                decision.ml_confidence_swing = prob_swing
                decision.ai_decision = "GHOST_EVALUATED"
                decision.ai_reason = f"ML Validator evaluated HOLD (Day: {prob_day*100:.1f}%, Swing: {prob_swing*100:.1f}%)"
                return decision
            except Exception as e:
                logger.error("ML Validation failed for %s HOLD: %s", symbol, e)
                decision.ai_decision = "GHOST_EVALUATED"
                decision.ai_reason = f"Bypassed: ML Model Error ({str(e)})"
                return decision

        logger.info("Requesting %s ML validation for %s %s decision...", mode.upper(), symbol, decision.action)

        try:
            prob_success = self.get_ml_confidence(trend_signal, sentiment_score, mode=mode)
            decision.ml_confidence = prob_success
            
            if decision.action == "BUY":
                # User requested swing confidence to be available for BUY decisions as well
                try:
                    prob_success_swing = self.get_ml_confidence(trend_signal_swing, sentiment_score, mode="swing")
                    decision.ml_confidence_swing = prob_success_swing
                except Exception as e:
                    logger.error("Swing ML Validation failed for %s BUY: %s", symbol, e)
                
                approved = prob_success >= buy_threshold
                reason = (
                    f"ML Validator ({mode.upper()}) {'APPROVED' if approved else 'REJECTED'} "
                    f"BUY (Confidence: {prob_success*100:.1f}%, threshold: {buy_threshold*100:.1f}%)"
                )
            elif decision.action == "SELL":
                decision.ml_confidence_swing = prob_success
                approved = prob_success <= 0.40
                reason = f"ML Validator ({mode.upper()}) {'APPROVED' if approved else 'REJECTED'} SELL (Confidence of upward trend: {prob_success*100:.1f}%)"

            if record_log:
                self._save_log(symbol, decision.action, bool(approved), reason)
            
            if approved:
                logger.info(f"ML Gate PASSED: {reason}")
                decision.ai_decision = "APPROVED"
            else:
                logger.info(f"ML Gate BLOCKED: {reason}")
                decision.ai_decision = "REJECTED"
                # Actually block the trade — change action to HOLD
                decision.action = "HOLD"
                decision.reason = reason
            decision.ai_reason = reason
            return decision
                
        except Exception as e:
            logger.error("ML Validation failed for %s: %s", symbol, e)
            reason_msg = f"Bypassed: ML Model Error ({str(e)})"
            self._save_log(symbol, decision.action, True, reason_msg)
            decision.ai_decision = "GHOST_APPROVED"
            decision.ai_reason = reason_msg
            return decision
