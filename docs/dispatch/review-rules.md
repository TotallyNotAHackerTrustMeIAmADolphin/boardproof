# Review rules: what a finding blocks, and the delta loop

Project rules of the adversarial review (playbook section 5, project values). CLAUDE.md names this
file; the reviewer and the session that owns the ticket follow it. Why the rules exist: `docs/HISTORY.md`
(incidents 2, 3 and 6).

- **What a finding blocks (owner, 2026-10-21; incident 6 in `docs/HISTORY.md`):** a review classes every finding
  BLOCKS or FOLLOW-UP. CLEAN means no BLOCKS finding; it does not mean no finding at all.
  - **BLOCKS:**
    - a BLOCKS finding from an earlier round that is not closed; a FOLLOW-UP never blocks;
    - an acceptance item not met: not built, or wrong for an input the item names or the ticket's
      tests cover. An input the code refuses with a true reason meets the item unless the item
      requires that input to succeed. Shrinking a claim never closes one. Only the manager
      moves an item to another ticket, and records the move and its reason in the ticket (owner,
      2026-12-23: "you call the shots, record your decisions and move on");
    - a regression the ticket's commits cause: behaviour that was right at the base or at the
      previous reviewed head and is wrong now, wherever it shows;
    - a fail-open path in code the ticket added or changed: an input it does not refuse that
      yields pass, ok or success instead of incomplete or refused (incident 3). Refusing that input
      with a true reason closes the finding; handling it fully is a FOLLOW-UP. An evasion form of a
      static scan or ratchet (FOLLOW-UP list) is not a fail-open path; a runtime guard has no such
      exemption;
    - a false claim in the lines the ticket wrote or changed, or in a verdict or value its code
      returns. Shrinking the claim to what the code proves closes it as well as widening the code
      does;
    - a guard or acceptance test that stays green when the key line it guards is broken, or an
      existing test weakened;
    - a breach of a CLAUDE.md hard rule or of a contract in the STANDARDS list of
      `docs/dispatch/reviewer.md`;
    - a tool that writes and does not read the write back (no test or central rule forces this and the
      next two, issue 880);
    - a tool that writes two or more files with no put-back when a later one fails;
    - a tool that swallows a failed write, so its answer does not say it failed.

    A second fail-open or wrong value of the same family makes the design itself the finding (a
    denylist, a special case per input), and only refusing everything not proven closes it (build
    ticket 67, round 3).
  - **FOLLOW-UP:**
    - an edge case outside the ticket's acceptance items that is not a fail-open path in its code;
    - a defect in code the delta did not touch, unless the delta causes it;
    - an over-refusal whose reason is true;
    - evasion of a static scan or ratchet: a form only an author aiming past the scan writes (a
      name built from strings, `getattr` on a computed string, `exec`, dunder or frame access).
      Forms ordinary code uses (aliases, lazy, local or class-body imports, wrappers, re-exports)
      are not evasion. The scan's docstring says it does not defend against evasion and names
      these classes; until it does, the claim is false and BLOCKS. A form in a named class is a
      FOLLOW-UP.
  - A delta review judges the delta and the findings it answers. It opens no new axis of attack on
    unchanged code; what it finds there is a FOLLOW-UP unless it is a regression the delta causes.
  - A finding that fits both lists BLOCKS, and so does one the reviewer and the manager class
    differently.
  - Builders fix BLOCKS findings, and a fix a reviewer finds lands in the same ticket (owner,
    2026-11-11: "fixes die ein reviewer findet sollten im selben ticket landen"). A FOLLOW-UP
    that is a pure fix (a test gap, a wording fix, a small hardening of code the ticket touched) is
    fixed on the ticket's branch before the merge, in the same fix round as the BLOCKS findings. It
    is not a ticket and not a comment list. Re-class before you file: a guard in code the ticket
    touched whose test survives its mutant is BLOCKS, not a FOLLOW-UP.
  - A FOLLOW-UP-only fix of 30 lines or fewer without new logic (counted as added plus removed lines
    of `git diff --stat`, tests included) needs no new review round: the same reviewer
    reads the diff and names the new head in the verdict, and it does not count as a delta review. A fix
    mixed into a BLOCKS round is reviewed in that round's delta. A larger or logic-changing fix is
    new code under review.
  - A new ticket is opened only for new knowledge, with the reason in one line: a production bug
    (a wrong value, or ok/success the user sees) in code the ticket did not touch, a measured fact,
    a design question, a scope decision or a feature request. A question only the owner can settle
    goes to the owner (label needs-owner), not into a build ticket.
  - "No merge without CLEAN" stays as it is. Findings from rounds before
    2026-10-21 are classed by the ticket's next review.
- **Each BLOCKS finding becomes a failing test before its fix; a FOLLOW-UP's test is written in the same fix round.** The reviewer's report gives each finding as the failing test that should exist.
- **The delta loop has no limit (owner, 2026-12-23: "always grant it. Remove the rule for a limit"):** fix, then review the
  delta, until the verdict is CLEAN. There is no limit on the number of delta reviews, and a further round needs no question
  to the owner. The loop never permits a merge without a CLEAN verdict. The owner, or the manager for the owner, may still move an open finding into a
  ticket by scope decision (an exception to the FOLLOW-UP rule above; never a hard-rule breach); one more delta review
  then judges what is left and gives the verdict. The earlier limit: `docs/HISTORY.md`.
