# Source from /etc/profile.d. Never start a process or issue a quota query here.
[ -n "${BASH_VERSION-}" ] && [ -n "${SSH_TTY-}" ] && [ -t 0 ] && [ -t 1 ] || return 0
[[ $- == *i* && $EUID != 0 && -z ${SLURM_JOB_ID-}${SLURM_JOBID-}${_SAI_QUOTA_SHOWN-} ]] || return 0
shopt -q login_shell || return 0

_sai_login_quota() {
    local root=${XDG_RUNTIME_DIR:-/run/user/$EUID} observed dimension extra label
    local cache=$root/sai-login-quota
    [[ $root == /* && -O $root && ! -L $root && -f $cache && ! -L $cache && -O $cache ]] || return 0
    IFS=' ' read -r -n 48 observed dimension extra 2>/dev/null < "$cache" || return 0
    [[ -z $extra && $observed =~ ^[0-9]{10}$ && -n ${EPOCHSECONDS-} ]] || return 0
    (( EPOCHSECONDS >= 10#$observed && EPOCHSECONDS - 10#$observed <= 3600 )) || return 0
    case $dimension in
        space) label=空间 ;;
        inodes) label=文件数 ;;
        space,inodes) label=空间和文件数 ;;
        *) return 0 ;;
    esac
    export _SAI_QUOTA_SHOWN=1
    printf '上次登录目录的%s用量已达配额的 80%% 或以上。\n' "$label"
}
_sai_login_quota
unset -f _sai_login_quota
