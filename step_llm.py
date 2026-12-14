"""One plain-text model call through Foam-Agent's own LLM service.

Used by step mode (v2) to translate a student's plotting request into a plot
spec. It runs as a subprocess with the same provider environment as the MCP
server (FOAMAGENT_MODEL_PROVIDER / FOAMAGENT_MODEL_VERSION / keys / CODEX_HOME),
so it uses exactly the model and credentials the job's other steps use.
Foam-Agent is imported read-only; nothing in it is modified.

    python step_llm.py request.json result.json
    request.json: {"system": str, "user": str}
    result.json:  {"ok": true, "text": str} | {"ok": false, "error": str}
"""

import json
import os
import sys


def main(request_path, result_path):
    with open(request_path) as f:
        req = json.load(f)
    foam_agent_dir = os.environ.get("FOAM_AGENT_DIR") or os.getcwd()
    sys.path[:0] = [os.path.join(foam_agent_dir, "src"), foam_agent_dir]
    try:
        from config import Config
        from utils import LLMService
        service = LLMService(Config())
        text = service.invoke(req["user"], system_prompt=req.get("system"), max_retries=2)
        out = {"ok": True, "text": str(text)}
    except Exception as e:
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    with open(result_path, "w") as f:
        json.dump(out, f)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
