#!/usr/bin/env python
"""AthExHelloWorld with the Gaudi auditors enabled.

Used to capture the auditor log formats shflow parses (see
verification/athena-helloworld-auditors.txt) and as the end-to-end check of
`shflow --trace athena ...`.  Run inside an asetup area:

    athena AuditorDemoConfig.py
"""
from AthenaConfiguration.AllConfigFlags import initConfigFlags
from AthenaConfiguration.MainServicesConfig import MainServicesCfg
from AthenaConfiguration.ComponentFactory import CompFactory
from AthExHelloWorld.HelloWorldConfig import HelloWorldCfg

flags = initConfigFlags()
flags.Exec.MaxEvents = 10
flags.fillFromArgs()
flags.lock()

cfg = MainServicesCfg(flags)
cfg.merge(HelloWorldCfg(flags))

# --- Gaudi auditors: the C++ workflow, without recompiling ---------------
# addAuditor creates the AuditorSvc and registers the auditor with it.
cfg.addAuditor(CompFactory.ChronoAuditor())
cfg.addAuditor(CompFactory.NameAuditor())
cfg.setAppProperty('AuditAlgorithms', True)
cfg.setAppProperty('AuditServices', True)
cfg.setAppProperty('AuditTools', True)

# wall-clock (TimeElapsed) next to the CPU-time rows in the exit report
cfg.addService(CompFactory.ChronoStatSvc(PrintEllapsedTime=True))

import sys
sys.exit(cfg.run().isFailure())
