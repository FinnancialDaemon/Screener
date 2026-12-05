"""In-memory Store used to test the CLI offline; it records history rows like the append-only tables do."""
from screener.profile import profile_hash
from screener.store import ACTOR, ProfileRow, pick_profile


class MemoryStore:
    def __init__(self):
        self.profiles = []            # ProfileRow (active ignored)
        self.activations = []         # (hash, at, actor)
        self.settings = {}
        self.history = []             # (at, key, old, new, actor, reason)
        self.closed = False

    def close(self):
        self.closed = True

    def _active_hash(self):
        return self.activations[-1][0] if self.activations else None

    def list_profiles(self):
        a = self._active_hash()
        return [ProfileRow(p.name, p.version, p.hash, p.body, p.created_at, p.hash == a)
                for p in sorted(self.profiles, key=lambda p: (p.name, p.version))]

    def active_profile(self):
        return next((p for p in self.list_profiles() if p.active), None)

    def resolve_profile(self, ref):
        return pick_profile(self.list_profiles(), ref)

    def put_profile(self, body, now):
        h = profile_hash(body)
        for p in self.profiles:
            if p.hash == h:
                return p, False
        v = max([p.version for p in self.profiles if p.name == body["name"]], default=0) + 1
        row = ProfileRow(body["name"], v, h, body, now)
        self.profiles.append(row)
        return row, True

    def activate(self, hash, now, actor=ACTOR):
        if self._active_hash() == hash:
            return False
        self.activations.append((hash, now, actor))
        return True

    def get_settings(self):
        return dict(sorted(self.settings.items()))

    def set_setting(self, key, value, now, actor=ACTOR, reason=None):
        old = self.settings.get(key)
        if old == value:
            return False
        self.settings[key] = value
        self.history.append((now, key, old, value, actor, reason))
        return True

    def unset_setting(self, key, now, actor=ACTOR, reason=None):
        if key not in self.settings:
            return False
        self.history.append((now, key, self.settings.pop(key), None, actor, reason))
        return True
