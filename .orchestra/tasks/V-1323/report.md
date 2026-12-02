# V-1323 — minimal Telegram topics

Before: every agent-origin incoming message ([from:worker], [auto-report], platform/system, broker) and every agent `send_message` call was posted to the orchestrator topic as its own important expandable message.
After: these fold into one compact line each inside the single live-edited collapsed ⚙️ progress message (`app/tg_bridge.py`: `_is_internal_chatter`, `_chatter_line`, `stream_logs`). Body text is not shown.
Unchanged: orchestrator replies (💬), user messages, kesha handoffs, files/charts/notify, native_request cards, errors, turn anchor.
Tests: tests/test_tg_*.py, wave11, audit0901, secret_mask_tg_proxy: 332 passed; 1 failure `test_handle_voice_delivers_word_uncertainty_to_agent` is environmental (Deepgram InvalidURL from proxy env), unrelated. check_instruction_contract OK.
Not deployed; needs restart to activate.
