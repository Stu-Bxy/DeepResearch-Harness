from functools import lru_cache
import os

import tiktoken


@lru_cache(maxsize=1)
def _encoding():
    model = os.getenv("OPENAI_MODEL", "gpt-4o")
    try:
        return tiktoken.encoding_for_model(model)
    except KeyError:
        return tiktoken.get_encoding("cl100k_base")


def count_tokens(text: str) -> int:
    return len(_encoding().encode(text, disallowed_special=()))


def truncate_to_tokens(text: str, token_limit: int) -> str:
    if token_limit <= 0:
        return ""
    encoding = _encoding()
    tokens = encoding.encode(text, disallowed_special=())
    if len(tokens) <= token_limit:
        return text
    return encoding.decode(tokens[:token_limit])
