# Stage brief: TEST-FIRST

Write tests in the workspace for the behaviour the spec describes. Do not implement it.

The plugin runs the project's verify command when you finish. The stage passes only if that
command fails: tests that pass before any implementation prove nothing. Do not weaken or delete
existing tests.
