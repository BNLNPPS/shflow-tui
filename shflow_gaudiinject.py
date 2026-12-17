#!/usr/bin/env python
"""Run an athena job with the Gaudi auditors enabled (no recompile).

`shflow --trace --gaudi-auditors athena ...` routes `python ... athena ...`
through this wrapper, inside shflow_pytrace.py (which keeps recording the
Python lines): the auditors whose messages shflow parses are switched on,
then the script runs unchanged.  Only AthenaConfiguration
(ComponentAccumulator) jobs are patched; anything else runs through
untouched, and a job's own auditor settings always win.
"""
import runpy
import sys


def enable_gaudi_auditors() -> bool:
    """Patch ComponentAccumulator.run to switch the auditors on first.

    Every step is best effort: a job that already configured an auditor or
    the ChronoStatSvc differently keeps its own settings.
    """
    try:
        from AthenaConfiguration.ComponentAccumulator import ComponentAccumulator
        from AthenaConfiguration.ComponentFactory import CompFactory
    except Exception:
        return False
    original = ComponentAccumulator.run

    def run(self, *args, **kwargs):
        for auditor in ("ChronoAuditor", "NameAuditor"):
            try:
                self.addAuditor(getattr(CompFactory, auditor)())
            except Exception:
                pass
        for prop in ("AuditAlgorithms", "AuditServices", "AuditTools"):
            try:
                self.setAppProperty(prop, True)
            except Exception:
                pass
        try:
            self.addService(CompFactory.ChronoStatSvc(PrintEllapsedTime=True))
        except Exception:
            pass
        return original(self, *args, **kwargs)

    ComponentAccumulator.run = run
    return True


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("shflow_gaudiinject: no script to run", file=sys.stderr)
        sys.exit(2)
    script = sys.argv[1]
    sys.argv = sys.argv[1:]
    if enable_gaudi_auditors():
        print("shflow: Gaudi auditors enabled (NameAuditor, ChronoAuditor)", file=sys.stderr)
    runpy.run_path(script, run_name="__main__")
