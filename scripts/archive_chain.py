"""Throttled, read-only access to the public chain reads used by the archive tools (stdlib only)."""
import http.client
import json
import re
import time
import urllib.error
import urllib.request

MAX_RESPONSE = 4 * 1024 * 1024
HASH_RE = re.compile(r"(?:0x)?([0-9a-fA-F]{64})")


def fetch(url: str, limit: int, timeout: float = 30) -> bytes:
    if not url.startswith(("https://", "http://")):
        raise ValueError("only http and https addresses are supported")
    request = urllib.request.Request(url, headers={"User-Agent": "wrfcoin-archive-tools/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        raise OSError(f"HTTP {error.code} from {url}") from None
    except http.client.HTTPException as error:
        raise OSError(f"broken answer from {url}: {type(error).__name__}") from None
    if len(data) > limit:
        raise ValueError(f"response from {url} is larger than {limit} bytes")
    return data


class Throttle:
    """At most `per_minute` calls a minute, evenly spaced."""

    def __init__(self, per_minute: float, clock=time.monotonic, sleep=time.sleep):
        if per_minute <= 0:
            raise ValueError("reads per minute must be above zero")
        self.gap, self.clock, self.sleep, self.last = 60.0 / per_minute, clock, sleep, None

    def wait(self) -> None:
        if self.last is not None:
            pause = self.last + self.gap - self.clock()
            if pause > 0:
                self.sleep(pause)
        self.last = self.clock()


class ChainApi:
    """`base` is a site root, for example the public website or your own backend."""

    TIP_PATH, BLOCK_PATH = "/api/blockchain/blocks", "/api/blockchain/blocks/{}"

    def __init__(self, base: str, per_minute: float = 25, fetcher=fetch, throttle=None, max_reads: int = 1000):
        self.base, self.fetcher = base.rstrip("/"), fetcher
        self.throttle = throttle or Throttle(per_minute)
        self.blocks, self.reads, self.max_reads = {}, 0, max_reads

    def get(self, path: str):
        if self.reads >= self.max_reads:
            raise ValueError(f"stopped: the limit of {self.max_reads} reads is used up")
        self.throttle.wait()
        self.reads += 1  # counted before the call, so a failed read counts too
        value = json.loads(self.fetcher(self.base + path, MAX_RESPONSE))
        if not isinstance(value, dict):
            raise ValueError(f"unexpected answer from {path}")
        return value

    def tip(self) -> int:
        blocks = self.get(self.TIP_PATH).get("blocks")
        heights = [b.get("height") for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []
        heights = [h for h in heights if type(h) is int]
        if not heights:
            raise ValueError("the chain read returned no blocks")
        return max(heights)

    def block(self, height: int) -> dict:
        if height not in self.blocks:
            block = self.get(self.BLOCK_PATH.format(height))
            if type(block.get("height")) is not int or block["height"] != height:
                raise ValueError(f"asked for block {height}, got {block.get('height')}")
            self.blocks[height] = block
        return self.blocks[height]

    def block_hash(self, height: int) -> bytes:
        match = HASH_RE.fullmatch(str(self.block(height).get("hash")))
        if not match:
            raise ValueError(f"block {height} has no hash")
        return bytes.fromhex(match.group(1))


class NodeApi(ChainApi):
    """The same block reads straight from a node's own API, so your own node needs no website in front."""

    TIP_PATH, BLOCK_PATH = "/chain/blocks?limit=1", "/chain/block/{}"

    def get(self, path: str):
        value = super().get(path)
        if value.get("ok") is not True or not isinstance(value.get("data"), dict):
            raise ValueError(f"unexpected answer from {path}")
        return value["data"]
