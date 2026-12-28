# llm-laptop-cluster

A compute cluster built from used laptops, with a central scheduler, for running
the work that AI coding agents generate.

## Purpose

AI coding agents rely on a language model that runs in a data centre. The work they
produce does not. Compiling code, running tests and carrying out simulations all
take place on the user's own computer, and depend on its processor.

This becomes a limit when several agents work at the same time. They compete for
the same processor, each one slows down, and there is less capacity to test their
work properly.

This project moves that work to a group of other computers. Agents submit jobs to
the cluster and receive the results, and the user's own computer remains available.

## How it works

One laptop acts as the hub and runs the scheduler. All agents submit their jobs to
it. The scheduler holds the queue, chooses a laptop for each job, and returns the
output when the job is complete.

Scheduling is centralised because agents have no knowledge of one another. Without
coordination, several agents could choose the same laptop and exhaust its memory.
The scheduler has a complete view of the cluster and assigns each job to the laptop
expected to finish it first.

After each job, the scheduler reports how much memory, processor capacity and time
was used compared with the amount requested. It uses these records to improve later
estimates.

Laptops in daily use can also join the cluster. They accept jobs only when their
owner is away.

## Suitable work

The cluster is suited to work that needs substantial processor time or can be
divided into parts, such as test suites, software builds, simulations and parameter
searches. Short tasks are better run locally. The cluster does not affect the speed
of the language model.

## Current status

The cluster has been in daily use since December 2026. It consists of six dedicated
laptops with about 60 processor cores in total, and two laptops in daily use.

It was built for one household and needs to be adapted for use elsewhere. The hub is
a single point of failure: no new jobs start while it is unavailable. The cluster
should be run on a private network and not be exposed to the internet.

## Documentation

- [USAGE.md](USAGE.md): commands, code layout, setup and tests
- [DESIGN.md](DESIGN.md): design decisions and the reasons for them
- [ONBOARDING.md](ONBOARDING.md): adding a laptop
- [NODES.md](NODES.md): the machines

## Licence

MIT. See [LICENSE](LICENSE).
