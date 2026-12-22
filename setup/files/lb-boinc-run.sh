#!/bin/bash
# The command of an lb filler job (lb-sched keeps one per laptop, see filler.json on
# wombat): tells lb-boinc-gov that BOINC may use $LB_CPUS cores while this job lives.
# lb-sched stops it (SIGTERM) the moment a real job needs the room; BOINC then pauses
# within seconds and its tasks resume from their own checkpoints next time.
W=/var/lib/lb-boinc/want.$$
echo "${LB_CPUS:-1}" > "$W"
trap 'rm -f "$W"; echo "lb-boinc-run: stopped, BOINC pauses"; exit 0' TERM INT HUP
echo "lb-boinc-run: BOINC may use ${LB_CPUS:-1} cores on $(hostname)"
end=$(( $(date +%s) + 12 * 3600 ))      # a fresh filler every 12 h keeps sizes current
while [ "$(date +%s)" -lt "$end" ]; do sleep 20 & wait $!; done
rm -f "$W"
