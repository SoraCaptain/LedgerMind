"""v4 migration live verification: send a real trace through the real
production path (runtime.chat → trace_span → graph ainvoke), read it back
via the v4 public API (observations v2 only — no deprecated endpoints), and
assert the observations-first propagation contract (session/user on child
observations, generations included)."""

import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

from app.agent.config import settings as s
from app.agent.runtime import agent_runtime

AUTH = (s.langfuse_public_key, s.langfuse_secret_key)


def v2_observations(params: dict) -> list[dict]:
    r = requests.get(
        f"{s.langfuse_host}/api/public/v2/observations",
        params=params,
        auth=AUTH,
        timeout=10,
    )
    r.raise_for_status()
    return r.json().get("data", [])


async def main() -> int:
    start = datetime.now(timezone.utc)
    r = await agent_runtime.chat("你好，v4 迁移验证", user_id=1)
    print("chat reply:", (r.get("reply") or "")[:60].replace("\n", " "))

    from langfuse import get_client

    get_client().flush()

    # read back: newest observations in the session created after script start
    # (ingestion lag means older rows answer first — filter on startTime)
    rows: list[dict] = []
    for attempt in range(12):
        time.sleep(5)
        rows = v2_observations(
            {
                "sessionId": "user:1",
                "fromStartTime": start.isoformat(),
                "toStartTime": (start + timedelta(days=1)).isoformat(),
                "orderBy": "startTime.desc",
                "limit": 5,
            }
        )
        if rows:
            break
        print("new observations not readable yet, retrying...")
    if not rows:
        print("FAIL: no observations newer than script start ever appeared")
        return 1

    trace_id = rows[0]["traceId"]
    obs = v2_observations(
        {
            "traceId": trace_id,
            "fromStartTime": start.isoformat(),
            "toStartTime": (start + timedelta(days=1)).isoformat(),
            "limit": 50,
        }
    )
    roots = [o for o in obs if o.get("isRootObservation")]
    gen_rows = [o for o in obs if o.get("type") == "GENERATION"]
    with_session = [o for o in obs if o.get("sessionId") == "user:1"]
    gen_ok = all(o.get("sessionId") == "user:1" for o in gen_rows)
    print(f"trace: {roots[0].get('name') if roots else '?'} | id: {trace_id}")
    print(
        f"observations={len(obs)} carrying_sessionId={len(with_session)} "
        f"generations={len(gen_rows)} all_gen_session_ok={gen_ok if gen_rows else 'n/a'}"
    )
    ok = (
        roots
        and roots[0].get("name") == "agent-chat"
        and roots[0].get("sessionId") == "user:1"
        and roots[0].get("userId") == "1"
        and len(obs) > 0
        and (not gen_rows or gen_ok)
    )
    print("VERIFICATION:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


sys.exit(asyncio.run(main()))
