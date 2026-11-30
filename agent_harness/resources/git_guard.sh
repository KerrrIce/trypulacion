#!/bin/sh
# trypulacion git guard (AM-001 prevention).
#
# An accident guard, NOT a security boundary: it sits first on a worker call's
# PATH only, so an absolute path such as /usr/bin/git bypasses it and the
# sandboxed child could even rewrite this file. It refuses the git commands
# that can hide or discard the user's uncommitted work — the AM-001 worker ran
# `git stash --include-untracked` — and tells the worker to report to its
# manager instead. Everything else is exec'd through the real git with the
# original argv unchanged, so ordinary status/diff/log/commit/branch work
# exactly as before.
#
# Subcommand detection skips git's global options (git.c handle_options):
# -C, -c, --git-dir, --work-tree, --namespace, --super-prefix, --config-env and
# --shallow-file consume a separate value; attached forms (-c k=v was rejected
# by git 2.55.0, -Cdir likewise) and every other leading option carry their
# value in the same token. Unknown leading options are assumed boolean; git
# itself rejects unknown global options before running anything.
#
# Conservative choices, on purpose (an accident guard should fail closed):
# - every `stash` subcommand is refused, not just push;
# - `checkout` passes only with -b/-B/--branch before `--` (new branches);
#   every other form — existing branches, commits, `checkout .` and
#   `checkout -- <paths>` path restoration — is refused, because shorthand
#   path restoration is easy to type by accident;
# - `reset` is refused only with --hard/--merge/--keep (before `--`).
# Git aliases that expand to a refused command are not detected.

REAL_GIT=@REAL_GIT@

block() {
    echo "git: '$1' is blocked by the trypulacion git guard." >&2
    echo "It could hide or discard the user's uncommitted work." >&2
    echo "Stop and report the situation to your manager; do not work around this guard." >&2
    exit 1
}

case $0 in
*/*) self_dir=$(CDPATH= cd "${0%/*}" && pwd) ;;
*) self_dir=$(pwd) ;;
esac
if [ ! -x "$REAL_GIT" ]; then
    # The recorded git is gone; fall back to the first git on PATH that is
    # not this wrapper itself.
    OLDIFS=$IFS
    IFS=:
    for dir in $PATH; do
        [ -n "$dir" ] || dir=.
        if [ -x "$dir/git" ] && [ ! "$dir/git" -ef "$0" ]; then REAL_GIT=$dir/git; break; fi
    done
    IFS=$OLDIFS
    [ -x "$REAL_GIT" ] || { echo "git guard: no real git found on PATH" >&2; exit 127; }
fi

# Classify only; the original argv is never modified before the exec.
sub=
skip=
paths=
create=
for arg in "$@"; do
    if [ -n "$skip" ]; then
        skip=
        continue
    fi
    if [ -z "$sub" ]; then
        case "$arg" in
            -C|-c|--git-dir|--work-tree|--namespace|--super-prefix|--config-env|--shallow-file)
                skip=1 ;;
            -C?*|-c?*|--git-dir=*|--work-tree=*|--namespace=*|--super-prefix=*|--config-env=*|--exec-path=*)
                ;;
            --)
                break ;;
            -*)
                ;;
            *)
                sub=$arg ;;
        esac
        continue
    fi
    case "$sub" in
        reset)
            if [ -z "$paths" ]; then
                case "$arg" in
                    --hard|--merge|--keep) block "reset $arg" ;;
                esac
            fi ;;
        checkout)
            if [ "$arg" = "--" ]; then
                paths=1
            elif [ -z "$paths" ]; then
                case "$arg" in
                    -b|-B|-b?*|-B?*|--branch|--branch=*) create=1 ;;
                esac
            fi ;;
    esac
    [ "$arg" = "--" ] && [ -z "$paths" ] && paths=1
done

case "$sub" in
    stash|clean|restore|switch|rebase)
        block "$sub" ;;
    checkout)
        [ -n "$create" ] || block "checkout (only -b/-B/--branch new branches pass)" ;;
esac

exec "$REAL_GIT" "$@"
