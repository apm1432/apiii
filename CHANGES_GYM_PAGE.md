# Gym tracker at /gym

- `GET /gym` -> `public/gym.html` (the Gym Plate Tracker page; plain static file, no DB/templating, cached 5 min).
- API: `/api/gym/logs` (GET `?date=` / `?exerciseId=`, POST single or `{logs:[...]}`, DELETE `?id=`) in `routes/gym.js`.
- Uses the app's existing mongoose connection (`MONGO_URI`), collection `gym_workout_logs`. No new package, no extra connection pool.
- Rate limited (240 req/min per IP). No login (same as the original gym app) - anyone who knows `/gym` can read/write logs.
- To change the page later edit only `public/gym.html` (it calls `API_BASE = '/api/gym/logs'`).
Files: routes/gym.js, public/gym.html, server.js (2 small additions).
