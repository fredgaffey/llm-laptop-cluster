/* Cluster Backup.app: runs lb.offsite as a child, so macOS asks for OneDrive access once, for this app only.
   Build and install: setup/files/install-offsite.sh */
#include <spawn.h>
#include <sys/wait.h>
extern char **environ;
int main(void) {
  char *a[] = {"/usr/bin/python3", "-m", "lb.offsite", "run", 0};
  pid_t p; int s;
  if (posix_spawn(&p, a[0], 0, 0, a, environ)) return 1;
  waitpid(p, &s, 0);
  return WIFEXITED(s) ? WEXITSTATUS(s) : 1;
}
