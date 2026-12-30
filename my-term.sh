# shellcheck shell=dash
# my-term.sh -- shared terminal prompts for POSIX dash tools.
#
# Source this library from a dash tool (a link or copy beside it):
#
#     . "$MY_DIR/my-term.sh"
#
# Functions:
#   term_key [--notes <DIR>] [--editor <CMD>] [--] <keys> [<question>]
#       Read one key at the terminal (w and b always offered: w writes a note
#       and asks again, b writes words and prints b). The chosen key is printed
#       on stdout. <keys> is space-separated (or |-separated when a label holds
#       spaces): house keys (y n o w b ? s @ u e v c q Q A) keep their shared
#       labels; other keys take <key>=<label>. Named keys: return, esc, space.
#   term_line [--] <question> [<value>]
#       Edit one line at the terminal (starting from <value>); print it on
#       stdout. Esc or Ctrl-D returns 1 with nothing on stdout.
#   term_secret [--] <question>
#       Read one hidden line at the terminal (typed text never shown); print it
#       on stdout. Ctrl-D returns 1 with nothing on stdout.
#
# Exit codes (all three):
#   0   answer printed on stdout
#   1   cancelled or end of input (Esc / Ctrl-D), nothing on stdout
#   2   no terminal, nothing read and nothing on stdout
#   64  usage error
#   130 interrupted (Ctrl-C), nothing on stdout
#
# When python3 and my_term.py are available, every call delegates to my_term.py
# (single-key reads, line editing, full-screen note editor with pasted images).
# Without them (e.g. a published clone without python3), the library falls back
# to plain POSIX reads on the terminal, keeping w, b, hidden echo and the
# no-terminal refusal so callers need no fallback code of their own.
#
# Optional environment variables:
#   MY_TERM_PY      path to my_term.py (empty/missing forces plain-read fallback)
#   MY_TERM_PYTHON  python3 command (empty/missing forces plain-read fallback)
#   MY_TERM_NOTES   directory for w and b notes (default: temp dir on demand)
#   MY_TERM_EDITOR  editor command for w and b (default: my_term.py's own editor)
#   MY_TERM_TTY     terminal device path (default: /dev/tty, else fd 0 & fd 2)

# Resolve symlinks on PATH and print its real path (POSIX: no readlink -f).
_mt_resolve() {
	local _p _l _d
	_p=$1
	while [ -L "$_p" ]; do
		_l=$(readlink "$_p") || break
		case $_l in
			/*) _p=$_l ;;
			*)
				case $_p in
					*/*) _p=${_p%/*}/$_l ;;
					*) _p=$_l ;;
				esac ;;
		esac
	done
	case $_p in
		*/*)
			_d=$(cd "${_p%/*}" 2>/dev/null && pwd -P) || { printf '%s\n' "$_p"; return 0; }
			printf '%s/%s\n' "$_d" "${_p##*/}" ;;
		*)
			_d=$(pwd -P 2>/dev/null) || { printf '%s\n' "$_p"; return 0; }
			printf '%s/%s\n' "$_d" "$_p" ;;
	esac
}

# Print the python3 command to use, or return 1 when unavailable.
_mt_find_python() {
	local _py
	if [ "${MY_TERM_PYTHON+x}" = x ]; then
		[ -n "$MY_TERM_PYTHON" ] || return 1
		_py=$(command -v "$MY_TERM_PYTHON" 2>/dev/null) || return 1
		printf '%s\n' "$_py"
		return 0
	fi
	_py=$(command -v python3 2>/dev/null) || return 1
	printf '%s\n' "$_py"
}

# Print the path to my_term.py, or return 1 when unavailable.
_mt_find_py() {
	local _self _dir _cand _real _rdir
	if [ "${MY_TERM_PY+x}" = x ]; then
		[ -n "$MY_TERM_PY" ] && [ -r "$MY_TERM_PY" ] || return 1
		printf '%s\n' "$MY_TERM_PY"
		return 0
	fi
	if [ -n "${0-}" ] && [ -e "$0" ]; then
		_self=$(_mt_resolve "$0")
		_dir=${_self%/*}
		for _cand in "$_dir/my_term.py" "$_dir/../lib/my_term.py"; do
			if [ -r "$_cand" ]; then
				printf '%s\n' "$_cand"
				return 0
			fi
		done
		for _cand in "$_dir/my-term.sh" "$_dir/../lib/my-term.sh"; do
			if [ -e "$_cand" ]; then
				_real=$(_mt_resolve "$_cand")
				_rdir=${_real%/*}
				if [ -r "$_rdir/my_term.py" ]; then
					printf '%s\n' "$_rdir/my_term.py"
					return 0
				fi
			fi
		done
	fi
	if [ -r "./my-term.sh" ] && [ -r "./my_term.py" ]; then
		printf '%s\n' "./my_term.py"
		return 0
	fi
	_cand=$(command -v my_term.py 2>/dev/null) || return 1
	[ -r "$_cand" ] || return 1
	printf '%s\n' "$_cand"
}

# Verify a terminal is available; sets _mt_tty_path to its device path, or ""
# when stdin (fd 0) and stderr (fd 2) are both terminals. Refuses (rc 2)
# without reading anything when there is no terminal.
_mt_tty() {
	local _who
	_who=$1
	_mt_tty_path=
	if [ "${MY_TERM_TTY+x}" = x ]; then
		if [ -n "$MY_TERM_TTY" ] && { [ -t 0 ] < "$MY_TERM_TTY"; } 2>/dev/null && { true > "$MY_TERM_TTY"; } 2>/dev/null; then
			_mt_tty_path=$MY_TERM_TTY
			return 0
		fi
		printf '%s: no terminal (%s)\n' "$_who" "${MY_TERM_TTY:-unset}" >&2
		return 2
	fi
	if { [ -t 0 ] < /dev/tty; } 2>/dev/null && { true > /dev/tty; } 2>/dev/null; then
		_mt_tty_path=/dev/tty
		return 0
	fi
	if [ -t 0 ] && [ -t 2 ]; then
		_mt_tty_path=
		return 0
	fi
	printf '%s: no terminal\n' "$_who" >&2
	return 2
}

# Shared house label for one key (mirrors my_term.KEY_LABELS).
_mt_house_label() {
	case $1 in
		y) printf 'yes' ;;
		n) printf 'no' ;;
		o) printf 'ok' ;;
		w) printf 'write' ;;
		b) printf 'back' ;;
		'?') printf 'unclear' ;;
		s) printf 'skip' ;;
		'@') printf 'later or agent' ;;
		u) printf 'undo' ;;
		e) printf 'edit' ;;
		v) printf 'view' ;;
		c) printf 'cycle' ;;
		q) printf 'quit' ;;
		Q) printf 'cancel' ;;
		A) printf 'apply' ;;
		esc) printf 'back' ;;
		*) return 1 ;;
	esac
}

# Format one key and its label as Prompt does: [y]es or [r]un or [Q] cancel.
_mt_format_part() {
	local _k _l _rest
	_k=$1
	_l=$2
	case $_k in
		return|esc|space) printf '[%s] %s' "$_k" "$_l"; return 0 ;;
	esac
	case $_l in
		"$_k"*)
			_rest=${_l#"$_k"}
			printf '[%s]%s' "$_k" "$_rest" ;;
		*)
			printf '[%s] %s' "$_k" "$_l" ;;
	esac
}

# Plain-read note writer for fallback term_key (fd 3 = tty in, fd 4 = tty out).
# Prints the saved file path on stdout; returns 1 if discarded or empty.
_mt_fallback_note() {
	local _kind _question _notes _editor _dir _made _tmp _body _target _rc
	_kind=$1
	_question=$2
	_notes=$3
	_editor=$4
	_dir=$_notes
	_made=0
	if [ -z "$_dir" ]; then
		_dir=$(mktemp -d "${TMPDIR:-/tmp}/my_term-note.XXXXXX") || return 1
		_made=1
	else
		mkdir -p -- "$_dir" || return 1
	fi
	if [ -n "$_editor" ]; then
		_tmp=$(mktemp "$_dir/.edit.XXXXXX") || { [ "$_made" = 1 ] && rmdir "$_dir" 2>/dev/null; return 1; }
		if [ -n "$_question" ]; then
			printf '# %s\n' "$_question" > "$_tmp"
		fi
		# shellcheck disable=SC2086  # editor may hold arguments, e.g. "vim -f"
		$_editor "$_tmp" <&3 >&4 2>&4
		_rc=$?
		if [ "$_rc" != 0 ]; then
			rm -f -- "$_tmp"
			[ "$_made" = 1 ] && rmdir "$_dir" 2>/dev/null
			return 1
		fi
		_body=$(sed '/^#/d' "$_tmp")
		rm -f -- "$_tmp"
	else
		if [ "$_kind" = w ]; then
			printf '    > note (Return to save, empty to cancel): ' >&4
		else
			printf '    > words sending it back (Return to save, empty to cancel): ' >&4
		fi
		IFS= read -r _body <&3 || _body=
	fi
	if [ -z "$_body" ]; then
		[ "$_made" = 1 ] && rmdir "$_dir" 2>/dev/null
		return 1
	fi
	if [ "$_kind" = w ]; then
		_target=$_dir/note.txt
	else
		_target=$_dir/back.txt
	fi
	_tmp=$(mktemp "$_dir/.note.XXXXXX") || return 1
	if ! { printf '%s\n' "$_body" > "$_tmp" && mv -f -- "$_tmp" "$_target"; }; then
		rm -f -- "$_tmp"
		return 1
	fi
	printf '%s\n' "$_target"
}

# Plain-read fallback for term_key (fd 3 = tty in, fd 4 = tty out).
_mt_fallback_key() {
	local _spec _question _notes _editor _sep _old_ifs _item _rk _rl _k _hl _line _keys _ans _ch _saved _matched _chk
	_spec=$1
	_question=$2
	_notes=$3
	_editor=$4
	case $_spec in
		*'|'*) _sep='|' ;;
		*) _sep=' ' ;;
	esac
	_line=
	_keys=' '
	_old_ifs=$IFS
	if [ "$_sep" = '|' ]; then
		IFS='|'
		# shellcheck disable=SC2086  # intentional split on |
		set -- $_spec
	else
		IFS=' 	
'
		# shellcheck disable=SC2086  # intentional split on whitespace
		set -- $_spec
	fi
	IFS=$_old_ifs
	if [ $# -eq 0 ]; then
		printf 'term_key: no keys given\n' >&2
		return 64
	fi
	for _item do
		_item=$(printf '%s' "$_item" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
		[ -n "$_item" ] || continue
		case $_item in
			*=*)
				_rk=$(printf '%s' "${_item%%=*}" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
				_rl=$(printf '%s' "${_item#*=}" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//') ;;
			*)
				_rk=$_item
				_rl= ;;
		esac
		case $_rk in
			return|RETURN|enter|ENTER) _k="return" ;;
			esc|ESC) _k="esc" ;;
			space|SPACE) _k="space" ;;
			*) _k=$_rk ;;
		esac
		if _hl=$(_mt_house_label "$_k"); then
			if [ -n "$_rl" ] && [ "$_rl" != "$_hl" ]; then
				printf 'term_key: house key %s keeps its shared label\n' "$_k" >&2
				return 64
			fi
			_rl=$_hl
		elif [ -z "$_rl" ]; then
			printf 'term_key: key %s needs a label\n' "$_k" >&2
			return 64
		fi
		case $_keys in
			*" $_k "*) ;;
			*)
				_keys="${_keys}${_k} "
				_line="${_line}${_line:+ }$(_mt_format_part "$_k" "$_rl")" ;;
		esac
	done
	for _k in w b; do
		case $_keys in
			*" $_k "*) ;;
			*)
				_keys="${_keys}${_k} "
				_hl=$(_mt_house_label "$_k")
				_line="${_line}${_line:+ }$(_mt_format_part "$_k" "$_hl")" ;;
		esac
	done
	[ -n "$_question" ] && printf '%s\n' "$_question" >&4
	while :; do
		printf '%s: ' "$_line" >&4
		if ! IFS= read -r _ans <&3; then
			printf '\n' >&4
			return 1
		fi
		if [ -z "$_ans" ]; then
			_ch="return"
		else
			_ch=$(printf '%s' "$_ans" | cut -c 1)
			[ "$_ch" = " " ] && _ch="space"
		fi
		if [ "$_ch" = w ]; then
			if _saved=$(_mt_fallback_note w "$_question" "$_notes" "$_editor"); then
				printf '    > note saved: %s\n' "$_saved" >&4
			fi
			continue
		fi
		if [ "$_ch" = b ]; then
			if _saved=$(_mt_fallback_note b "$_question" "$_notes" "$_editor"); then
				printf '    > back note saved: %s\n' "$_saved" >&4
				printf 'b\n'
				return 0
			fi
			continue
		fi
		_matched=0
		for _chk in $_keys; do
			if [ "$_chk" = "$_ch" ]; then
				_matched=1
				break
			fi
		done
		if [ "$_matched" = 1 ]; then
			if [ "$_ch" = space ]; then
				printf ' \n'
			else
				printf '%s\n' "$_ch"
			fi
			return 0
		fi
		printf "    > '%s' is no key here\n" "$_ch" >&4
	done
}

# Plain-read fallback for term_line (fd 3 = tty in, fd 4 = tty out).
_mt_fallback_line() {
	local _question _value _ans
	_question=$1
	_value=$2
	if [ -n "$_value" ]; then
		printf '%s[%s] ' "$_question" "$_value" >&4
	else
		printf '%s' "$_question" >&4
	fi
	if ! IFS= read -r _ans <&3; then
		printf '\n' >&4
		return 1
	fi
	if [ -z "$_ans" ] && [ -n "$_value" ]; then
		printf '%s\n' "$_value"
	else
		printf '%s\n' "$_ans"
	fi
}

# Plain-read fallback for term_secret (fd 3 = tty in, fd 4 = tty out).
# Runs in a subshell so stty and INT/TERM traps never touch the caller's shell.
_mt_fallback_secret() {
	(
		_question=$1
		_saved=$(stty -g <&3 2>/dev/null) || { printf 'term_secret: stty failed\n' >&2; exit 2; }
		_restore() { stty "$_saved" <&3 2>/dev/null; }
		trap '_restore; printf "\n" >&4; exit 130' INT
		trap '_restore; printf "\n" >&4; exit 143' TERM HUP
		printf '%s' "$_question" >&4
		stty -echo <&3 2>/dev/null || { _restore; printf 'term_secret: stty -echo failed\n' >&2; exit 2; }
		_rc=0
		IFS= read -r _ans <&3 || _rc=1
		_restore
		printf '\n' >&4
		[ "$_rc" = 0 ] || exit 1
		printf '%s\n' "$_ans"
	)
}

# Ask one key at the terminal (w and b always offered); print the key on stdout.
term_key() {
	local _notes _editor _python _py _spec _question _rc
	_notes=${MY_TERM_NOTES:-}
	_editor=${MY_TERM_EDITOR:-}
	while [ $# -gt 0 ]; do
		case $1 in
			--notes)
				[ $# -ge 2 ] || { printf 'term_key: --notes takes a directory\n' >&2; return 64; }
				_notes=$2; shift 2 ;;
			--editor)
				[ $# -ge 2 ] || { printf 'term_key: --editor takes a command\n' >&2; return 64; }
				_editor=$2; shift 2 ;;
			--) shift; break ;;
			-*) printf 'term_key: unknown option %s\n' "$1" >&2; return 64 ;;
			*) break ;;
		esac
	done
	if [ $# -lt 1 ] || [ $# -gt 2 ]; then
		printf 'usage: term_key [--notes <DIR>] [--editor <CMD>] <keys> [<question>]\n' >&2
		return 64
	fi
	_spec=$1
	_question=${2-}
	_mt_tty term_key || return $?
	if _python=$(_mt_find_python) && _py=$(_mt_find_py); then
		set -- "$_python" -I -S "$_py" key
		[ -n "$_mt_tty_path" ] && set -- "$@" --tty "$_mt_tty_path"
		[ -n "$_notes" ] && set -- "$@" --notes "$_notes"
		[ -n "$_editor" ] && set -- "$@" --editor "$_editor"
		set -- "$@" -- "$_spec"
		[ -n "$_question" ] && set -- "$@" "$_question"
		"$@"
		return $?
	fi
	if [ -n "$_mt_tty_path" ]; then
		_mt_fallback_key "$_spec" "$_question" "$_notes" "$_editor" 3<> "$_mt_tty_path" 4>&3
	else
		_mt_fallback_key "$_spec" "$_question" "$_notes" "$_editor" 3<&0 4>&2
	fi
	_rc=$?
	return "$_rc"
}

# Read one line edited in place at the terminal; print it on stdout.
term_line() {
	local _python _py _question _value _has_val _rc
	while [ $# -gt 0 ]; do
		case $1 in
			--) shift; break ;;
			-*) printf 'term_line: unknown option %s\n' "$1" >&2; return 64 ;;
			*) break ;;
		esac
	done
	if [ $# -lt 1 ] || [ $# -gt 2 ]; then
		printf 'usage: term_line <question> [<value>]\n' >&2
		return 64
	fi
	_question=$1
	_value=${2-}
	_has_val=0
	[ $# -eq 2 ] && _has_val=1
	_mt_tty term_line || return $?
	if _python=$(_mt_find_python) && _py=$(_mt_find_py); then
		set -- "$_python" -I -S "$_py" line
		[ -n "$_mt_tty_path" ] && set -- "$@" --tty "$_mt_tty_path"
		set -- "$@" -- "$_question"
		[ "$_has_val" = 1 ] && set -- "$@" "$_value"
		"$@"
		return $?
	fi
	if [ -n "$_mt_tty_path" ]; then
		_mt_fallback_line "$_question" "$_value" 3<> "$_mt_tty_path" 4>&3
	else
		_mt_fallback_line "$_question" "$_value" 3<&0 4>&2
	fi
	_rc=$?
	return "$_rc"
}

# Read one hidden line at the terminal (typed text never shown); print it on stdout.
term_secret() {
	local _python _py _question _rc
	while [ $# -gt 0 ]; do
		case $1 in
			--) shift; break ;;
			-*) printf 'term_secret: unknown option %s\n' "$1" >&2; return 64 ;;
			*) break ;;
		esac
	done
	if [ $# -ne 1 ]; then
		printf 'usage: term_secret <question>\n' >&2
		return 64
	fi
	_question=$1
	_mt_tty term_secret || return $?
	if _python=$(_mt_find_python) && _py=$(_mt_find_py); then
		set -- "$_python" -I -S "$_py" secret
		[ -n "$_mt_tty_path" ] && set -- "$@" --tty "$_mt_tty_path"
		set -- "$@" -- "$_question"
		"$@"
		return $?
	fi
	if [ -n "$_mt_tty_path" ]; then
		_mt_fallback_secret "$_question" 3<> "$_mt_tty_path" 4>&3
	else
		_mt_fallback_secret "$_question" 3<&0 4>&2
	fi
	_rc=$?
	return "$_rc"
}
