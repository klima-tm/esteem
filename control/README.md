# Bot control

- [Instructions](instructions/) define how the bot handles consultations, owner commands, and conversation summaries. The original Markdown paths point to these files so existing services can still find them.
- [Tests and checks](tests/) verify the control features.
- `server.py` and the other Python modules here run owner commands, manager handoffs, and conversation memory.
- `state/` and the local database contain private operational data.

For wording and formatting in customer messages, edit [COMMUNICATION.md](../knowledge/COMMUNICATION.md).

From the project root, run the automated suite with:

```sh
PYTHONPATH=control python3 -m unittest discover -s control/tests
```

The optional checks in `tests/` are run directly with `PYTHONPATH=control`. The live interpreter check uses the configured model subscription.
