# Gym tracker at /gym  (now with accounts: name + 4-digit PIN)

- `GET /gym` -> `public/gym.html` (plain static file, cached 5 min).
- **Login screen**: simple name (2-20 chars) + 4-digit PIN. "नवीन खाते बनवा" creates an account, "Login" opens it. Header shows `👤 name  Logout`.
- **Separate data per user**: every log is stored with the owner's `userId`; `/api/gym/logs` (GET / POST / DELETE) only ever reads / writes / deletes the logs of the token's owner. Nobody can see or change another person's data. Browser copies are also kept per user (two people on one phone do not mix).
- **PIN safety**: PIN is stored only as a bcrypt hash. 5 wrong PINs lock that account for 15 minutes; login/register are also rate limited per IP. Names are unique (case-insensitive). Token (90 days) is signed with `JWT_SECRET` and is useless for the main site (and vice versa).
- Collections: `gym_users` (name, hashed PIN), `gym_workout_logs` (+ `userId`; unique index is now `userId + id`, the old `id` index is dropped automatically).
- **Old logs (made before login existed)** have no owner. Set env `GYM_OWNER_NAME=<your name>`; when you register that name for the first time, all old logs become yours. (Without it they stay in the DB but nobody sees them.)
- Not included (kept simple): "forgot PIN" / change PIN - an admin must delete the user from `gym_users`.
- Keep `JWT_SECRET` set in the environment, otherwise everybody is logged out on every restart.

API: `POST /api/gym/register {name,pin}`, `POST /api/gym/login {name,pin}` -> `{ok,token,name}`; `/api/gym/logs` needs `Authorization: Bearer <token>`.
Files: routes/gym.js, public/gym.html, server.js (unchanged).
