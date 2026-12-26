# MEGAZERG

Read [MEGAZERG](skills/megazerg/SKILL.md) before coordinating a project. Use the user's language. Treat sample plans as examples and preserve the user's own brief.

For changes to the skill, run these checks from the repository root.

~~~sh
python skills/megazerg/scripts/swarm.py doctor
python -B -m unittest discover -s skills/megazerg/tests -v
~~~

Keep project ledgers, private inputs and credentials out of version control. Report the actual execution mode, completed checks and limitations.
