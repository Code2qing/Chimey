def format_duration(seconds: float) -> str:
    """自适应格式化时间耗时：小于 1 秒显示毫秒（如 3.2ms），大于等于 1 秒显示秒（如 1.25s）"""
    if seconds < 0:
        return "0.0ms"
    if seconds < 1.0:
        return f"{seconds * 1000:.1f}ms"
    return f"{seconds:.2f}s"
