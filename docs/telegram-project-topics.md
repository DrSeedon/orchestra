# Isolated project topics in Telegram

A project topic accepts incident and read-only diagnostic requests and publishes explicitly selected status updates. Telegram grants visibility at the group level. Use a dedicated private forum supergroup. In `allowlist` mode its membership is limited to the confirmed owner, approved participants and the existing bot. In `members` mode Telegram's current group membership determines who can submit events. Keep owner topics, personal history and other access groups in separate chats.

Give the existing bot administrator access to the private project group so it can verify membership. Creating the topic through the bot also requires Telegram's Manage Topics permission. The owner confirms the group, topic and participant IDs before enabling the route. An unbound participant can send `/project_id` in a direct message to the bot to obtain their own numeric ID. This command grants no access. The owner verifies who supplied the ID separately.

Configure `data/tg-project-channels.json` on the server and update it atomically. The file is runtime data. Use file permissions 0600. Each binding contains one existing orchestrator session UUID and its exact project scope, one numeric supergroup ID and non-General topic ID, the owner ID, an access mode and optional participant labels and IDs, a public project label, an activation epoch in Unix seconds, and code-to-label mappings for objects, symptoms and statuses. The runtime reads the file on demand. Remove a binding to stop ingress and publication and invalidate queued events for that binding.

Example using synthetic values:

```json
[
  {
    "session_id": "d0b3342f-c423-460f-a1c6-657f7a965dbc",
    "scope": "/projects/demo",
    "chat_id": -1001234567890,
    "thread_id": 42,
    "owner_id": 10001,
    "access_mode": "allowlist",
    "operators": {"Оператор": 10002},
    "label": "Демонстрация",
    "enabled_after": 1795670000,
    "targets": {"stand": "Основной объект"},
    "symptoms": {"offline": "нет ответа"},
    "statuses": {
      "checking": "Идёт проверка.",
      "onsite": "Нужна помощь на площадке.",
      "recovered": "Работоспособность подтверждена."
    }
  }
]
```

The owner and configured participants can use:

- `/project` to see the available commands and codes.
- `/project report stand offline` to open an incident.
- `/project check stand` to request read-only diagnostics.
- `/project window stand` to report that the object is available for a check.
- `/project recovered stand` to report that operation has resumed.
- `/project status` to read the latest explicitly shared status.

The bound orchestrator uses `publish_project_status(status="checking", incident=422, address="Оператор")` to publish a configured status. The event number and mention are optional. Use only public project labels and status text in the local configuration. The Telegram commands and status tool authorize no deployments, restarts or changes to equipment or access.

With `"access_mode": "members"`, the `operators` map may be empty. A plain
text message creates a request with its Telegram event number. The
orchestrator receives the structured request and can reply to that event
number with a configured status. Keep personal conversations in a separate
group. Raw chat history and file payloads stay in their originating chat.

Set `mirror_from_log_id` to the bound session's current maximum log ID
to opt in to the future text transcript. The relay copies the user's new
text prompts and the agent's new user-facing text replies, using the same
formatting as the regular Orchestra Telegram log view. The confirmed
group owner can talk to the orchestrator directly in the project topic.
Participants continue to send structured project requests. Their own
messages are already visible in the Telegram topic and are not echoed
by the relay. The relay omits internal events, tool output and the archive,
and redacts attachment references, private links and recognized secrets.
