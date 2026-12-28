"""Agora V2 SDK 适配层（面向外部开发者、游戏桥接与史实小说工坊）。"""

from .novel_studio import (
    HistoricalTimescale,
    build_novel_dossier,
    compute_adaptive_timescale,
    export_novel_dossier,
)

__all__ = [
    "HistoricalTimescale",
    "compute_adaptive_timescale",
    "build_novel_dossier",
    "export_novel_dossier",
]
