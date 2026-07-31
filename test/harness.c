/* Exercises the brk #0xf00d blessing protocol against a debugger.
 *
 * bless_executable_region/detach_debugger/create_rw_mirror are copied
 * verbatim from RetroArch's pkg/apple/JITSupport.m, so the codegen the
 * daemon sees here is the codegen it sees in RetroArch.  Keep them in
 * sync if that file changes.  Everything else is checking.
 *
 * TXM does not exist off-device, so this validates the debugger side of
 * the protocol -- brk decode, register read, per-page blessing writes,
 * pc advance, auto-continue -- not TXM enforcement.
 *
 * Build/run: ./run.sh
 */

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <signal.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/ucontext.h>
#include <mach/mach.h>
#include <libkern/OSCacheControl.h>

static volatile bool s_brk_trapped;
static void brk_trap_handler(int sig, siginfo_t *info, void *ctx)
{
   s_brk_trapped = true;
   ((ucontext_t *)ctx)->uc_mcontext->__ss.__pc += 4;
}

static bool bless_executable_region(void *ptr, size_t size)
{
   struct sigaction prev, act = {};
   act.sa_sigaction = brk_trap_handler;
   act.sa_flags     = SA_SIGINFO;
   sigemptyset(&act.sa_mask);
   sigaction(SIGTRAP, &act, &prev);
   s_brk_trapped = false;
   __asm__ volatile(
      "mov x0, %0\n"
      "mov x1, %1\n"
      "mov x16, #1\n"
      "brk #0xf00d"
      :: "r"(ptr), "r"(size)
      : "x0", "x1", "x16", "memory"
   );
   sigaction(SIGTRAP, &prev, NULL);
   return !s_brk_trapped;
}

static void detach_debugger(void)
{
   struct sigaction prev, act = {};
   act.sa_sigaction = brk_trap_handler;
   act.sa_flags     = SA_SIGINFO;
   sigemptyset(&act.sa_mask);
   sigaction(SIGTRAP, &act, &prev);
   s_brk_trapped = false;
   __asm__ volatile(
      "mov x16, #0\n"
      "brk #0xf00d"
      ::: "x16", "memory"
   );
   sigaction(SIGTRAP, &prev, NULL);
}

static void *create_rw_mirror(void *rx, size_t size)
{
   vm_address_t rw = 0;
   vm_prot_t cur = 0, max = 0;
   kern_return_t kr = vm_remap(mach_task_self(), &rw, size, 0,
                               VM_FLAGS_ANYWHERE, mach_task_self(),
                               (vm_address_t)rx, FALSE,
                               &cur, &max, VM_INHERIT_DEFAULT);
   if (kr != KERN_SUCCESS)
      return NULL;
   if (mprotect((void *)rw, size, PROT_READ | PROT_WRITE) != 0)
   {
      vm_deallocate(mach_task_self(), rw, size);
      return NULL;
   }
   return (void *)rw;
}

static volatile bool s_segv_caught;
static void segv_handler(int sig, siginfo_t *info, void *ctx)
{
   s_segv_caught = true;
   ((ucontext_t *)ctx)->uc_mcontext->__ss.__pc += 4;
}

/* A dynarec faults on purpose and repairs the access itself. */
static bool signal_reaches_handler(void)
{
   struct sigaction prev, act = {};
   size_t page = sysconf(_SC_PAGESIZE);
   void *gone  = mmap(NULL, page, PROT_READ, MAP_ANON | MAP_PRIVATE, -1, 0);

   if (gone == MAP_FAILED)
      return false;
   munmap(gone, page);

   act.sa_sigaction = segv_handler;
   act.sa_flags     = SA_SIGINFO;
   sigemptyset(&act.sa_mask);
   sigaction(SIGSEGV, &act, &prev);
   s_segv_caught = false;
   { volatile int *bad = (volatile int *)gone; (void)*bad; }
   sigaction(SIGSEGV, &prev, NULL);
   return s_segv_caught;
}

#define PAGE_16K 0x4000

/* Every page must carry the debugger's fill byte, or the region only
 * looks blessed. */
static int count_unblessed(const uint8_t *rx, size_t size)
{
   int missing = 0;
   for (size_t off = 0; off < size; off += PAGE_16K)
      if (rx[off] != 0x69)
         missing++;
   return missing;
}

int main(int argc, char **argv)
{
   size_t mb   = (argc > 1) ? strtoul(argv[1], NULL, 10) : 4;
   bool   exec = (argc > 2 && !strcmp(argv[2], "exec"));
   size_t size = mb * 1024 * 1024;

   printf("[harness] pid=%d requesting %zu MB (%zu pages)\n",
          getpid(), mb, size / PAGE_16K);
   fflush(stdout);

   /* Give an external debugger time to attach before the first brk. */
   {
      const char *gate = getenv("RA_BLESS_WAIT");
      if (gate)
      {
         int waited = 0;
         printf("[harness] waiting for %s\n", gate);
         fflush(stdout);
         while (access(gate, F_OK) != 0 && waited < 1200)
         {
            usleep(100000);
            waited++;
         }
         printf("[harness] gate %s\n",
                access(gate, F_OK) ? "TIMED OUT" : "opened");
         fflush(stdout);
      }
   }

   void *rx = mmap(NULL, size, PROT_READ | PROT_EXEC,
                   MAP_ANON | MAP_PRIVATE, -1, 0);
   if (rx == MAP_FAILED)
   {
      printf("[harness] FAIL mmap r-x: %s\n", strerror(errno));
      return 1;
   }
   printf("[harness] rx=%p\n", rx);
   fflush(stdout);

   bool blessed = bless_executable_region(rx, size);
   printf("[harness] bless returned %s (sigtrap handler %s)\n",
          blessed ? "true" : "false",
          s_brk_trapped ? "FIRED - debugger did not handle brk"
                        : "did not fire");

   int missing = count_unblessed((const uint8_t *)rx, size);
   printf("[harness] pages missing fill byte: %d\n", missing);

   void *rw = create_rw_mirror(rx, size);
   printf("[harness] rw mirror=%p\n", rw);

   if (rw && exec)
   {
      /* mov w0, #42 ; ret */
      static const uint32_t code[] = { 0x52800540, 0xD65F03C0 };
      memcpy(rw, code, sizeof(code));
      sys_icache_invalidate(rx, sizeof(code));
      printf("[harness] calling jit stub...\n");
      fflush(stdout);
      int (*fn)(void) = (int (*)(void))rx;
      printf("[harness] jit stub returned %d (want 42)\n", fn());
   }

   printf("[harness] deliberate SIGSEGV reached our handler: %s\n",
          signal_reaches_handler() ? "yes" : "NO");

   detach_debugger();
   printf("[harness] past detach_debugger\n");

   bool pass = blessed && missing == 0 && rw != NULL;
   printf("[harness] %s\n", pass ? "PASS" : "FAIL");
   fflush(stdout);
   return pass ? 0 : 1;
}
