# Self-healing acceptance probe

Status: **retired**

Automatic fix execution is retired. This probe describes a behavior the
current system deliberately no longer performs.

This mission deliberately exercises the harness's bounded auto-fix machinery. The first verification fails by design through a stateful marker command. The harness must then recover unattended through a fix run. A subsequent verification confirms that the bounded recovery completed successfully.
