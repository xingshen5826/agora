"""无损 Prompt 瘦身器与隐式前缀缓存优化器（零第三方依赖）。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


def estimate_tokens(text: str) -> int:
    """零依赖粗略估算中英混合文本的 token 数（中文约 1.5 字/token，ASCII 约 4 字符/token）。"""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_cnt = len(text) - non_ascii
    return max(1, int(round(non_ascii / 1.45 + ascii_cnt / 3.8)))


@dataclass
class CompactStats:
    raw_chars: int
    compact_chars: int
    raw_est_tokens: int
    compact_est_tokens: int
    saved_chars_pct: float
    saved_tokens_pct: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "raw_chars": self.raw_chars,
            "compact_chars": self.compact_chars,
            "raw_est_tokens": self.raw_est_tokens,
            "compact_est_tokens": self.compact_est_tokens,
            "saved_chars_pct": self.saved_chars_pct,
            "saved_tokens_pct": self.saved_tokens_pct,
        }


class LosslessPromptCompactor:
    """无损 JSON 状态瘦身器：剔除空值/冗余缩进/过长浮点/历史窗口尾部，不丢失决策有效信息。"""

    def __init__(
        self,
        *,
        float_decimals: int = 2,
        drop_empty: bool = True,
        drop_zero_fields: Sequence[str] = (),
        list_window_limits: Optional[Dict[str, int]] = None,
        default_max_list_len: Optional[int] = None,
    ) -> None:
        self.float_decimals = int(float_decimals)
        self.drop_empty = bool(drop_empty)
        self.drop_zero_fields = set(drop_zero_fields)
        self.list_window_limits = dict(list_window_limits or {})
        self.default_max_list_len = default_max_list_len

    def clean_obj(self, obj: Any, *, _key: str = "") -> Any:
        if isinstance(obj, float):
            r = round(obj, self.float_decimals)
            return int(r) if r.is_integer() else r
        if isinstance(obj, dict):
            out: Dict[str, Any] = {}
            for k, v in obj.items():
                if v is None and self.drop_empty:
                    continue
                if k in self.drop_zero_fields and isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0:
                    continue
                cleaned = self.clean_obj(v, _key=str(k))
                if self.drop_empty and (cleaned == "" or cleaned == [] or cleaned == {}):
                    continue
                out[k] = cleaned
            return out
        if isinstance(obj, list):
            limit = self.list_window_limits.get(_key, self.default_max_list_len)
            seq = obj[-limit:] if (limit is not None and limit > 0 and len(obj) > limit) else obj
            cleaned_list = [self.clean_obj(x, _key=_key) for x in seq]
            if self.drop_empty:
                cleaned_list = [x for x in cleaned_list if x not in (None, "", [], {})]
            return cleaned_list
        return obj

    def compact_json(self, state: Any) -> Tuple[str, CompactStats]:
        raw_str = json.dumps(state, ensure_ascii=False, indent=2) if not isinstance(state, str) else state
        cleaned = self.clean_obj(state) if not isinstance(state, str) else state
        compact_str = (
            json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
            if not isinstance(cleaned, str)
            else re.sub(r"[ \t]+", " ", cleaned).strip()
        )
        raw_c, cmp_c = max(1, len(raw_str)), len(compact_str)
        raw_t, cmp_t = max(1, estimate_tokens(raw_str)), estimate_tokens(compact_str)
        stats = CompactStats(
            raw_chars=raw_c,
            compact_chars=cmp_c,
            raw_est_tokens=raw_t,
            compact_est_tokens=cmp_t,
            saved_chars_pct=round((raw_c - cmp_c) / raw_c * 100.0, 2),
            saved_tokens_pct=round((raw_t - cmp_t) / raw_t * 100.0, 2),
        )
        return compact_str, stats

    @staticmethod
    def state_fingerprint(state: Any, *, ignore_keys: Sequence[str] = ("week", "turn", "tick", "timestamp")) -> str:
        """计算去除时间/回合号后的核心状态指纹，用于判断本回合是否与上回合几乎无变化（支持空闲跳帧）。"""
        ign = set(ignore_keys)

        def _strip(x: Any) -> Any:
            if isinstance(x, dict):
                return {k: _strip(v) for k, v in sorted(x.items()) if k not in ign}
            if isinstance(x, list):
                return [_strip(i) for i in x]
            if isinstance(x, float):
                return round(x, 2)
            return x

        payload = json.dumps(_strip(state), ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# 常见破坏隐式前缀缓存的动态变量特征
_CACHE_BREAKER_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("日期/时间戳", re.compile(r"\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\b")),
    ("回合/周数变量", re.compile(r"(?:第\s*\d+\s*[周回合天年]|(?:week|turn|round|day|step)\s*[:=#]?\s*\d+)", re.IGNORECASE)),
    ("随机ID/UUID", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)),
)


@dataclass
class CacheAuditResult:
    system_est_tokens: int
    min_cache_threshold: int
    meets_threshold: bool
    cache_breakers: List[str] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)

    @property
    def cache_ready(self) -> bool:
        return self.meets_threshold and not self.cache_breakers

    def to_dict(self) -> Dict[str, Any]:
        return {
            "system_est_tokens": self.system_est_tokens,
            "min_cache_threshold": self.min_cache_threshold,
            "meets_threshold": self.meets_threshold,
            "cache_ready": self.cache_ready,
            "cache_breakers": list(self.cache_breakers),
            "recommendations": list(self.recommendations),
        }


class PrefixCacheOptimizer:
    """检查并规范化静态前缀，最大化 DashScope / OpenAI / DeepSeek 隐式前缀缓存命中率。"""

    def __init__(self, *, min_cache_tokens: int = 1024) -> None:
        self.min_cache_tokens = int(min_cache_tokens)

    def audit_system_prompt(self, system_prompt: str) -> CacheAuditResult:
        est = estimate_tokens(system_prompt)
        breakers: List[str] = []
        for label, pat in _CACHE_BREAKER_PATTERNS:
            m = pat.search(system_prompt)
            if m:
                breakers.append(f"检测到动态字段[{label}]: `{m.group(0)}`")
        recs: List[str] = []
        if breakers:
            recs.append("请把回合数/时间戳/动态状态全部移到 user 消息末尾，确保 system 消息逐回合字节级完全一致。")
        if est < self.min_cache_tokens:
            recs.append(
                f"当前 system 约 {est} tokens，低于主流隐式缓存触发线（{self.min_cache_tokens} tokens）。"
                "建议把静态世界规则、工具 Schema 说明、固定输出样例合并进 system 前缀，从而让全部 Agent 共享低价缓存。"
            )
        return CacheAuditResult(
            system_est_tokens=est,
            min_cache_threshold=self.min_cache_tokens,
            meets_threshold=(est >= self.min_cache_tokens),
            cache_breakers=breakers,
            recommendations=recs,
        )

    def build_messages(
        self,
        *,
        system_static: str,
        user_dynamic: str,
        extra_static_context: str = "",
    ) -> List[Dict[str, str]]:
        """强制“静态前缀在前、动态状态在后”的标准消息排列，确保前缀字节零漂移。"""
        sys_full = system_static.strip()
        if extra_static_context.strip():
            sys_full = sys_full + "\n\n" + extra_static_context.strip()
        return [
            {"role": "system", "content": sys_full},
            {"role": "user", "content": user_dynamic},
        ]
