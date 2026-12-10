"""Run the nine baseline questions through the agent on prod and save the answers
(plus which tools were called) to a local JSON file for review.

Never prints or stores raw customer message text: just the agent's final answers,
tool call names/args, and timing.

Run from the project folder:
    .venv/bin/python checks/run_nine_questions.py
    .venv/bin/python checks/run_nine_questions.py --only 1 5 6   # just some questions
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / "cooklist_insights_agent" / ".env")
sys.path.insert(0, str(ROOT))

from google.adk.runners import InMemoryRunner  # noqa: E402
from google.genai import types  # noqa: E402

from cooklist_insights_agent.agent import root_agent  # noqa: E402

QUESTIONS = [
    (1, "What are the most common things people ask for (recipes, meal plans, products, dietary needs)?"),
    (2, "Which dishes and ingredients come up the most?"),
    (3, "Do the topics change week to week?"),
    (4, "What do people complain about when they click thumbs-down?"),
    (5, "What do people ask for that Cooklist can't do?"),
    (6, "In how many conversations does the user give up without getting anything useful?"),
    (7, "How often does a conversation end with something added to the cart?"),
    (8, "Which types of requests lead to a cart add, and which don't?"),
    (9, "Do users return for more conversations?"),
]

OUT_PATH = Path(__file__).parent / "nine_questions_results.json"


async def ask(runner, user_id, qid, prompt):
    session = await runner.session_service.create_session(app_name="nine_q", user_id=user_id)
    msg = types.Content(role="user", parts=[types.Part(text=prompt)])
    answer, tool_calls = "", []
    t0 = time.time()
    async for event in runner.run_async(user_id=user_id, session_id=session.id, new_message=msg):
        for part in event.content.parts if event.content and event.content.parts else []:
            if part.function_call:
                tool_calls.append({"tool": part.function_call.name, "args": dict(part.function_call.args or {})})
            elif part.text and event.is_final_response() and not part.text.startswith("SQL run for this answer"):
                answer += part.text
    return {"id": qid, "question": prompt, "answer": answer, "tool_calls": tool_calls, "seconds": round(time.time() - t0, 1)}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", type=int, nargs="*", default=None)
    args = ap.parse_args()

    runner = InMemoryRunner(agent=root_agent, app_name="nine_q")
    qs = [q for q in QUESTIONS if args.only is None or q[0] in args.only]
    results = []
    for qid, prompt in qs:
        print(f"[{qid}/9] asking...", flush=True)
        r = await ask(runner, f"user_q{qid}", qid, prompt)
        print(f"[{qid}/9] done in {r['seconds']}s, {len(r['tool_calls'])} tool call(s)")
        results.append(r)

    existing = json.loads(OUT_PATH.read_text()) if OUT_PATH.exists() else {}
    for r in results:
        existing[str(r["id"])] = r
    OUT_PATH.write_text(json.dumps(existing, indent=2, default=str))
    print(f"\nSaved to {OUT_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
