"""Replies that never properly ended: stuck repeating themselves, or cut off at the output limit.

Small local models sometimes write the same lines over and over until they hit the output limit. The API
reports that like any other end of a reply, so without this a job would count as finished."""

MAX_RETRIES = 2             # in a row (a finished step starts the count again); after that the job is reported as failed
RETRY_TEMPERATURE = 0.8     # at a low temperature a stuck model tends to repeat word for word
TEXT_SPAN = 3000            # characters of exact repetition before a reply counts as stuck
CALL_SPAN = 8000            # more for tool calls: files can really contain many identical lines
MIN_REPEATS = 6
MAX_PERIOD = 2000           # longest block looked for
CHECK_EVERY = 400
KEY = 40


def loop_start(text: str, span: int = TEXT_SPAN) -> int | None:
    """Where the text could be cut to keep one copy of the block it keeps repeating, or None if it doesn't."""
    n = len(text)
    if n < span:
        return None
    key, at = text[-KEY:], n - KEY
    for _ in range(20):     # the key can also occur inside the block, so try several distances
        at = text.rfind(key, max(0, n - KEY - MAX_PERIOD), at + KEY - 1)
        if at < 0:
            return None
        period = n - KEY - at
        need = max(span, period * MIN_REPEATS)
        if n >= need and text[n - need + period:] == text[n - need:n - period]:
            start = n - need
            while start > 0 and text[start - 1] == text[start - 1 + period]:
                start -= 1
            return start + period
    return None


def trim(text: str) -> str:
    """The text with a repeating end reduced to one copy."""
    end = loop_start(text)
    return text if end is None else text[:end].rstrip() + "\n…"


class Watch:
    """Follows one streamed reply. feed() returns True once it's stuck."""

    def __init__(self):
        self.tails, self.unchecked, self.stuck = {}, {}, False

    def feed(self, delta: dict) -> bool:
        pieces = [("think", delta.get("reasoning_content"), TEXT_SPAN), ("text", delta.get("content"), TEXT_SPAN)]
        pieces += [(("call", c.get("index", 0)), (c.get("function") or {}).get("arguments"), CALL_SPAN) for c in delta.get("tool_calls") or []]
        for kind, piece, span in pieces:
            if not piece:
                continue
            tail = self.tails[kind] = (self.tails.get(kind, "") + piece)[-(max(span, MAX_PERIOD * MIN_REPEATS) + KEY):]
            self.unchecked[kind] = self.unchecked.get(kind, 0) + len(piece)
            if self.unchecked[kind] >= CHECK_EVERY:
                self.unchecked[kind] = 0
                self.stuck = self.stuck or loop_start(tail, span) is not None
        return self.stuck


def retry(history: list, stuck: bool):
    """Tell the model why it's being asked again. The unfinished reply is left out: seeing itself repeat
    is what keeps a model repeating."""
    note = ("[encore stopped your last reply: " + ("you were writing the same thing over and over."
            if stuck else "it hit the output limit before you finished.") +
            " It was thrown away, and none of its tool calls ran. Carry on from here: think briefly, then take the next "
            "step or give your answer. Write long files in several smaller parts.]")
    last = history[-1]
    if isinstance(last.get("content"), str) and last.get("role") in ("user", "tool"):
        last["content"] += "\n\n" + note
    else:
        history.append({"role": "user", "content": note})


def notice(stuck: bool) -> str:
    return ("The model got stuck repeating itself" if stuck else "The model hit its output limit before finishing") + ", so encore had it try again."


def reason(stuck: bool) -> RuntimeError:
    """Why a backup model takes over."""
    return RuntimeError("it kept repeating itself" if stuck else "it kept hitting its output limit")


def failure(stuck: bool) -> str:
    return (("The model kept getting stuck repeating itself" if stuck else "The model kept hitting its output limit before finishing") +
            f", also after {MAX_RETRIES} more tries, so this isn't finished. Send \"continue\" or run it again, " +
            ("or try another model." if stuck else "or raise max output tokens for this model."))
