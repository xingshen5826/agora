"""允许通过 `python -m tools.llm_cost_saver` 或 `python -m llm_cost_saver` 直接运行 Prompt 体检。"""

from .diagnose import main

if __name__ == "__main__":
    raise SystemExit(main())
