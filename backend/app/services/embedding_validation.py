"""Shared validation for document and page embedding results."""

import math


def validate_embedding(result):
    model = result.get("model")
    dimensions = result.get("dimensions")
    embedding = result.get("embedding")
    if not isinstance(model, str) or not model.strip() or len(model) > 128:
        raise ValueError("Embedding response has no valid model name.")
    if (
        isinstance(dimensions, bool)
        or not isinstance(dimensions, int)
        or not 1 <= dimensions <= 16000
        or not isinstance(embedding, (list, tuple))
        or len(embedding) != dimensions
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in embedding
        )
    ):
        raise ValueError("Embedding response has invalid dimensions or vector values.")
