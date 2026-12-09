# Custom models (lists): your own model name that round-robins only over its own models

`auto` is NOT changed. In addition you can make as many custom model names as you like, e.g. `autolite` = all your lite models.
A client that sends `model: "autolite"` is served exactly like auto (round-robin over key x model, RPM / RPD / TPM / cooldowns /
manual blocks, 503 high-demand rotation, parallel users each get their own slot) but ONLY by the models of that list.

## Dashboard (/logs -> 🧩 Custom models (lists))
* ➕ New custom model: name + tick the models (from your Models card) -> Save. ✏️ Edit changes the ticks, 🗑 Delete removes it.
* 📋 Copy name: use that name as the `model` in your client. It also appears in `/v1/models` and `/api/tags`.
* Saved in MongoDB (`wapi_model_pools`) + `wapi/model_pools.json`, so it survives restarts / redeploys.

## API (`Authorization: Bearer <PASSWORD>`; nginx path `/router/model_pool`)
```
GET    /model_pool
POST   /model_pool {"name":"autolite","models":["gemini-3.1-flash-lite","gemini-3.5-flash-lite"]}   create / replace
POST   /model_pool {"action":"add","name":"autolite","model":"..."}   |   {"action":"remove",...}
POST   /model_pool {"action":"delete","name":"autolite"}              (or DELETE ?name=autolite)
```

## Rules
* Each custom model has its OWN round-robin counter (busy `auto` traffic does not disturb it).
* Inside a list all models are equal (no "lite last" / "last order"); the global "use first model until exhausted" mode does not apply to lists.
* Blocked models of the list are skipped. If no model of the list is usable the client gets the normal error - it never spills over to models outside the list.
* Sticky tool-call pins on a model outside the list are not used for that custom model.
* The name must not be `auto`/`default`/... or an existing model name; letters, digits, `. _ -` only. Only models already in the Models card can be put in a list.
* Changed: `wapi/smart_router.py`, `nginx.conf` (new `/router/model_pool` location -> needs a redeploy/nginx reload).
