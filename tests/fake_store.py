"""An in-memory Upstash for tests: answers the REST pipeline `store.py` posts."""
import json

URL, TOKEN = "https://fake.upstash.io", "t0ken"


class FakeUpstash:
    def __init__(self):
        self.data, self.ttl, self.lists, self.commands = {}, {}, {}, []
        self.fail = None                        # an exception to raise, or an HTTP code

    def post(self, url, json=None, timeout=None, headers=None, allow_redirects=True):
        if isinstance(self.fail, Exception):
            raise self.fail
        assert url == URL + "/pipeline" and headers == {"Authorization": f"Bearer {TOKEN}"}
        assert allow_redirects is False
        return _Resp(self.fail or 200, [{"result": self.run(*c)} for c in _wire(json)])

    def run(self, op, *a):
        self.commands.append((op, *a))
        if op == "SET":
            self.data[a[0]] = a[1]
            self.ttl[a[0]] = a[3] if len(a) > 2 else None
            return "OK"
        if op == "MGET":
            return [self.data.get(k) for k in a]
        rows = self.lists.setdefault(a[0], [])
        if op == "LREM":
            rows[:] = [r for r in rows if r != a[2]]
        elif op == "LPUSH":
            rows.insert(0, a[1])
        elif op == "LTRIM":
            del rows[a[2] + 1:]
        elif op == "LRANGE":
            return rows[a[1]:a[2] + 1]
        else:
            raise AssertionError(f"unknown command {op}")
        return 1


def _wire(commands):
    return json.loads(json.dumps(commands))           # what JSON really carries


class _Resp:
    def __init__(self, code, body):
        self.status_code, self.body = code, body

    def json(self):
        return self.body


def install(monkeypatch):
    """A fresh fake store, switched on; background writes happen at once."""
    from windroute import store
    fake = FakeUpstash()
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", URL + "/")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", TOKEN)
    monkeypatch.setattr(store.requests, "post", fake.post)
    monkeypatch.setattr(store._writer, "submit", lambda fn, *a: fn(*a))
    return fake
