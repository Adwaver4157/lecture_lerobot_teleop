# Instructor guide to initial motor setup and replacement

Configured motors keep their IDs when you change computers. If a motor does not respond, check power, wiring and the port first. Use assembly or replacement records to confirm which motors require programming. The examples use follower. Substitute leader when appropriate.

After running `pixi install` on the setup computer, register the port for the arm you are preparing (e.g. `pixi run set-port follower`). For an SO-100, specify the arm type as described in step 5.1.

- One replacement (ID 2, shoulder_lift) — `pixi run setup-motors follower --motor 2`
- Only if all six are unconfigured — `pixi run setup-motors follower`

Verify the role, port and targets before typing the confirmation phrase. At each prompt, connect only the named motor to the controller. Check that the motor has no cable to another motor before pressing Enter. When configuring all six, swap motors at each prompt. Restore the chain and check both arms in [step 5.2](../README.md).
