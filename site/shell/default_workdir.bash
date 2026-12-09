# Sourced by the shared interactive login profile; native Slurm owns the default.
_sai_default_context_inner() {
    local LC_ALL=C
    local username config key equal value extra cluster='' rows
    local row_cluster account row_user partition lineage suffix parent candidate selected='' selected_account=''
    local home_root=/home org_root=/org
    local token='^[a-z][a-z0-9_-]{0,63}$'

    username=$(id -un) || return 1
    [[ $username != *$'\n'* && $username =~ $token ]] || return 1
    config=$(timeout 2s scontrol show config 2>/dev/null) || return 1
    while read -r key equal value extra; do
        [[ $key == ClusterName && $equal == = ]] || continue
        [[ $value =~ $token && -z $extra && -z $cluster ]] || return 1
        cluster=$value
    done <<< "$config"
    [[ -n $cluster ]] || return 1

    rows=$(timeout 2s sacctmgr -nP show assoc OnlyDefaults \
        where "user=$username" "cluster=$cluster" \
        format=Cluster,Account,User,Partition,Lineage 2>/dev/null) || return 1
    [[ -n $rows && ${#rows} -le 32768 ]] || return 1
    while IFS='|' read -r row_cluster account row_user partition lineage extra; do
        [[ $row_cluster == "$cluster" && $row_user == "$username" \
            && $account =~ $token && -z $extra ]] || return 1
        [[ $partition != */* ]] || return 1
        suffix=/0-$username/${partition:+$partition/}
        [[ $lineage == *"$suffix" ]] || return 1
        lineage=${lineage%"$suffix"}
        case $account in
            private-"$username")
                [[ $lineage == /"$account" ]] || return 1
                candidate=$home_root/$username
                ;;
            private-*) return 1 ;;
            proj-*)
                parent=${lineage%/"$account"}
                parent=${parent#/}
                [[ $parent =~ $token && $lineage == /"$parent"/"$account" ]] || return 1
                candidate=$org_root/$parent/$account
                ;;
            *)
                [[ $lineage == /"$account" ]] || return 1
                candidate=$org_root/$account/$username
                ;;
        esac
        [[ -z $selected || $selected == "$candidate" ]] || return 1
        selected=$candidate
        selected_account=$account
    done <<< "$rows"
    [[ -n $selected ]] || return 1
    printf '%s\t%s\n' "$selected_account" "$selected"
}

_sai_default_context() {
    local _sai_nocase=0 _sai_ret=0
    if shopt -q nocasematch; then
        _sai_nocase=1
        shopt -u nocasematch
    fi
    _sai_default_context_inner "$@" || _sai_ret=$?
    (( _sai_nocase )) && shopt -s nocasematch
    return "$_sai_ret"
}

_sai_infer_dir_account_inner() {
    local LC_ALL=C
    local path=${1:-} username=${2:-}
    local token='^[a-z][a-z0-9_-]{0,63}$'
    local rest part root owner child
    local -a components=()
    _SAI_INFERRED_ACCOUNT=''
    [[ -n $path && ${#path} -le 4096 && $path == /* && -n $username ]] || return 1
    rest=${path#/}
    while [[ -n $rest ]]; do
        if [[ $rest == */* ]]; then
            part=${rest%%/*}
            rest=${rest#*/}
        else
            part=$rest
            rest=''
        fi
        [[ -n $part && $part != . ]] || continue
        if [[ $part == .. ]]; then
            if (( ${#components[@]} > 0 )); then
                unset 'components[${#components[@]}-1]'
                components=("${components[@]}")
            fi
        else
            components+=("$part")
        fi
    done
    (( ${#components[@]} >= 2 )) || return 1
    root=${components[0]}
    owner=${components[1]}
    child=${components[2]:-}
    [[ $root != *$'\n'* && $owner != *$'\n'* && $root =~ $token && $owner =~ $token ]] || return 1
    if [[ $root == org ]]; then
        if [[ $child != *$'\n'* && $child =~ $token && $child == proj-* ]]; then
            _SAI_INFERRED_ACCOUNT=$child
            return 0
        fi
        _SAI_INFERRED_ACCOUNT=$owner
        return 0
    fi
    [[ $root == home && $owner == "$username" ]] || return 1
    [[ -z $child || $child != workdir_* ]] || return 1
    _SAI_INFERRED_ACCOUNT=private-$username
    return 0
}

_sai_infer_dir_account() {
    local _sai_nocase=0 _sai_ret=0
    if shopt -q nocasematch; then
        _sai_nocase=1
        shopt -u nocasematch
    fi
    _sai_infer_dir_account_inner "$@" || _sai_ret=$?
    (( _sai_nocase )) && shopt -s nocasematch
    return "$_sai_ret"
}

_sai_apply_prompt_badge() {
    [[ -n ${PS1:-} && -n ${_SAI_PROMPT_BADGE:-} ]] || return 0
    if [[ -n ${_SAI_PROMPT_APPLIED_BADGE:-} && $PS1 == *"${_SAI_PROMPT_APPLIED_BADGE}"* ]]; then
        if [[ ${_SAI_PROMPT_APPLIED_BADGE} != "${_SAI_PROMPT_BADGE}" ]]; then
            PS1="${PS1%%"${_SAI_PROMPT_APPLIED_BADGE}"*}${_SAI_PROMPT_BADGE}${PS1#*"${_SAI_PROMPT_APPLIED_BADGE}"}"
            _SAI_PROMPT_APPLIED_BADGE=$_SAI_PROMPT_BADGE
        fi
        return 0
    fi
    if [[ $PS1 != *"${_SAI_PROMPT_BADGE}"* ]]; then
        PS1="${_SAI_PROMPT_BADGE}${PS1}"
    fi
    _SAI_PROMPT_APPLIED_BADGE=$_SAI_PROMPT_BADGE
}

_sai_update_prompt() {
    local _sai_rc=$?
    local _sai_nocase=0
    if shopt -q nocasematch; then
        _sai_nocase=1
        shopt -u nocasematch
    fi
    if [[ $PWD == "${_SAI_PROMPT_LAST_PWD:-}" \
        && ${_SAI_LOGIN_ACCOUNT:-} == "${_SAI_PROMPT_LAST_DEFAULT:-}" \
        && -n ${_SAI_PROMPT_BADGE:-} ]]; then
        _sai_apply_prompt_badge
        (( _sai_nocase )) && shopt -s nocasematch
        return "$_sai_rc"
    fi
    local LC_ALL=C
    local _sai_phys_pwd _sai_token='^[a-z][a-z0-9_-]{0,63}$'
    if _sai_phys_pwd=$(builtin pwd -P 2>/dev/null && printf x); then
        _sai_phys_pwd=${_sai_phys_pwd%$'\n'x}
    else
        _sai_phys_pwd=$PWD
    fi
    if _sai_infer_dir_account_inner "$_sai_phys_pwd" "${_SAI_PROMPT_USER:-}"; then
        _SAI_PROMPT_ACCOUNT=$_SAI_INFERRED_ACCOUNT
        _SAI_PROMPT_ACCOUNT_SOURCE=directory
        _SAI_PROMPT_BADGE="[acct:$_SAI_PROMPT_ACCOUNT] "
    elif [[ ${_SAI_LOGIN_ACCOUNT:-} != *$'\n'* && ${_SAI_LOGIN_ACCOUNT:-} =~ $_sai_token ]]; then
        _SAI_PROMPT_ACCOUNT=$_SAI_LOGIN_ACCOUNT
        _SAI_PROMPT_ACCOUNT_SOURCE=default
        _SAI_PROMPT_BADGE="[acct:$_SAI_LOGIN_ACCOUNT (default)] "
    else
        _SAI_PROMPT_ACCOUNT=''
        _SAI_PROMPT_ACCOUNT_SOURCE=unresolved
        _SAI_PROMPT_BADGE='[acct:unresolved] '
    fi
    unset _SAI_INFERRED_ACCOUNT
    _sai_apply_prompt_badge
    _SAI_PROMPT_LAST_PWD=$PWD
    _SAI_PROMPT_LAST_DEFAULT=${_SAI_LOGIN_ACCOUNT:-}
    (( _sai_nocase )) && shopt -s nocasematch
    return "$_sai_rc"
}

_sai_install_prompt() {
    _SAI_PROMPT_USER=$(id -un 2>/dev/null) || return 0
    local _sai_decl
    _sai_decl=$(declare -p PROMPT_COMMAND 2>/dev/null || true)
    if [[ $_sai_decl == 'declare -a '* ]]; then
        local _sai_item
        for _sai_item in "${PROMPT_COMMAND[@]}"; do
            if [[ $_sai_item == _sai_update_prompt ]]; then
                _sai_update_prompt
                return 0
            fi
        done
        PROMPT_COMMAND+=(_sai_update_prompt)
    else
        case $'\n'${PROMPT_COMMAND:-}$'\n' in
            *$'\n'_sai_update_prompt$'\n'*|*_sai_update_prompt\;*|*\;_sai_update_prompt*) ;;
            *)
                if [[ -n ${PROMPT_COMMAND:-} ]]; then
                    PROMPT_COMMAND="${PROMPT_COMMAND}"$'\n_sai_update_prompt'
                else
                    PROMPT_COMMAND=_sai_update_prompt
                fi
                ;;
        esac
    fi
    _sai_update_prompt
}

# A nested shell, a job, or an explicit initial directory keeps its location.
if [[ $- == *i* && $UID != 0 && -z ${SLURM_JOB_ID:-} && -z ${SLURM_JOBID:-} \
    && -z ${_SAI_LOGIN_DIRECTORY_ENTERED:-} ]] \
    && shopt -q login_shell; then
    export _SAI_LOGIN_DIRECTORY_ENTERED=1
    if _sai_login_context=$(_sai_default_context); then
        IFS=$'\t' read -r _SAI_LOGIN_ACCOUNT _sai_login_directory <<< "$_sai_login_context"
        export _SAI_LOGIN_ACCOUNT
        if [[ $PWD == "$HOME" ]] && ! builtin cd -- "$_sai_login_directory" 2>/dev/null; then
            printf '%s\n' 'SAI: the default identity directory is unavailable; current directory retained.' >&2
        fi
    else
        printf '%s\n' 'SAI: the default identity could not be resolved; current directory retained.' >&2
    fi
    unset _sai_login_directory _sai_login_context
fi

if [[ $- == *i* && $UID != 0 ]]; then
    _sai_install_prompt
fi
