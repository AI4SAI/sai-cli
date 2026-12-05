# Sourced by the shared interactive login profile; native Slurm owns the default.
_sai_default_context() {
    local username config key equal value extra cluster='' rows
    local row_cluster account row_user partition lineage suffix parent candidate selected='' selected_account='' home_root=/home
    local token='^[a-z][a-z0-9_-]{0,63}$'

    username=$(id -un) || return 1
    [[ $username =~ $token ]] || return 1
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
                candidate=/org/$parent/$account
                ;;
            *)
                [[ $lineage == /"$account" ]] || return 1
                candidate=/org/$account/$username
                ;;
        esac
        [[ -z $selected || $selected == "$candidate" ]] || return 1
        selected=$candidate
        selected_account=$account
    done <<< "$rows"
    [[ -n $selected ]] || return 1
    printf '%s\t%s\n' "$selected_account" "$selected"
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
