# Instructor guide to initial motor setup and replacement

Leave configured arms unchanged. Use assembly or replacement records to confirm which motors require programming. The examples use follower. Substitute leader when appropriate.

After running `pixi install` on the setup computer, register the port for the arm you are preparing (e.g. `pixi run set-port follower`). For an SO-100, specify the arm type as described in step 5.1.

- One replacement (ID 2, shoulder_lift) — `pixi run setup-motors follower --motor 2`
- Only if all six are unconfigured — `pixi run setup-motors follower`

Verify the role, port and targets before typing the confirmation phrase. Connect only the requested motor, one at a time. Restore the chain and check both arms in [step 5.2](../README.md).
