# Подготовка текста

[`domains.py`](domains.py) нормализует домены, [`masking.py`](masking.py) маскирует чувствительные фрагменты перед внешним вызовом, [`prompt_injection.py`](prompt_injection.py) выявляет признаки подмены инструкции. Решение по этим признакам принимает [модерация](../moderation/README.md).
