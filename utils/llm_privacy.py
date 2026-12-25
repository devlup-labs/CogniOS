"""Keep process aliases local to one provider request."""
import re

import config


def redact_messages(messages, names):
    """Return provider messages and a local alias-to-name lookup."""
    if config.LLM_PRIVACY_MODE == "off":
        return messages, {}

    names = {name for name in names if isinstance(name, str) and name}
    if not names:
        return messages, {}

    # Match longer names first (e.g. python3.12 before python3).
    choices = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    pattern = re.compile(r"(?<!\w)(?:" + choices + r")(?!\w)")
    original = "\n".join(message["content"] for message in messages)
    aliases = {}
    index = 0

    def replace(match):
        nonlocal index
        name = match.group()
        if name not in aliases:
            index += 1
            while f"proc_{index}" in original:
                index += 1
            aliases[name] = f"proc_{index}"
        return aliases[name]

    outgoing = [{**m, "content": pattern.sub(replace, m["content"])} for m in messages]
    return outgoing, {alias: name for name, alias in aliases.items()}


def restore_names(text, aliases):
    if not aliases or not isinstance(text, str):
        return text
    return re.sub(r"\bproc_\d+\b", lambda m: aliases.get(m.group(), m.group()), text)
