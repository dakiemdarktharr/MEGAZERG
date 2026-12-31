# MEGAZERG

Read [MEGAZERG](skills/megazerg/SKILL.md) before coordinating a project. Use the user's language. Treat sample plans as examples and preserve the user's own brief.

For changes to the skill, run these checks from the repository root.

~~~sh
python skills/megazerg/scripts/swarm.py doctor
python -B skills/megazerg/scripts/check.py
~~~

The check command runs the unit tests and the CLI regression. It fails on a missing or failed test and on any skip that required.json does not permit. Add the ID of each new test to skills/megazerg/tests/required.json. Never remove an ID to make the check pass.

Keep project ledgers, private inputs and credentials out of version control. Report the actual execution mode, completed checks and limitations.
