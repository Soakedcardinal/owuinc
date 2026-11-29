# Installing owuinc

Pick an existing model or create one — this example uses a model named `owuinc`.

## 1. Add the tool

1. **Workspace > Tools > + New Tool > New Tool**.

   ![New Tool](assets/new-tool-button.png)

2. Name it, e.g. `owuinc`.
3. Paste the contents of [`owuinc/owuinc.py`](./owuinc/owuinc.py).
4. **Save > Confirm**.

## 2. Admin valves

On the tool in Workspace (**gear icon > Valves**), set `Nextcloud Base URL` — timeouts and access policy as needed.

## 3. User valves

Each user connects their own Nextcloud account in the Model Controls dropdown (gear icon). Create an app password in Nextcloud (**Profile icon > Personal Settings > Security**) and copy the username from your WebDAV URL (**Files app > Files settings**): `.../remote.php/dav/files/<THIS>/`.

## 4. Wire up the model

1. **Workspace > Models > `owuinc`** → add to the system prompt:

   ```text
   Task Priorities: 1 = high, 9 = low, 0 = none
   Calendar Functions: Provide start and end arguments as an ISO 8601-style string without a timezone offset, e.g. 2026-02-01T15:30.
   Default calendar_name: Personal
   Default list_name: Tasks
   ```

2. **Capabilities** → match the screenshot.

   ![Recommended Capabilities](assets/recommended-capabilities.png)

   Built-in tool schemas add overhead that can hurt function-calling reliability — re-enable individual ones later if needed.

3. **Tools** → tick the `owuinc` checkbox.
4. **Save & Update**.

## 5. Context injector (optional)

[`startup_context_injector`](./startup_context_injector.py) puts your Nextcloud files at the top of every chat.

1. **Admin Panel > Functions > + New Function**.
2. Paste the contents of [`startup_context_injector.py`](./startup_context_injector.py).
3. **Save**, then fill the valves (same Nextcloud credentials as the tool).
4. Enable it globally in **Admin Panel > Functions**.
