/* SPDX-License-Identifier: Apache-2.0
 * Read-only queue projection using the installed Slurm client library.
 * See README.md for the linked executable's distribution terms.
 */
#include <slurm/slurm.h>
#include <ctype.h>
#include <getopt.h>
#include <pwd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

/* API_CURRENT in each supported upstream release's META. */
#define SLURM_SERIES (SLURM_VERSION_NUMBER >> 8)
#if SLURM_SERIES == (SLURM_VERSION_NUM(25, 11, 0) >> 8)
#define EXPECTED_SLURM_API_MAJOR 44
#elif SLURM_SERIES == (SLURM_VERSION_NUM(26, 5, 0) >> 8)
#define EXPECTED_SLURM_API_MAJOR 45
#elif SLURM_SERIES == (SLURM_VERSION_NUM(26, 11, 0) >> 8)
#define EXPECTED_SLURM_API_MAJOR 46
#else
#error "Build with Slurm 25.11, 26.05 or 26.11 headers and the corresponding client library"
#endif

/* Exported by the same Slurm client library used by squeue. */
extern char *slurm_job_state_string(uint32_t state);
extern char *slurm_job_state_reason_string(uint32_t reason);
extern uint32_t slurm_job_state_num(const char *state);

struct selections {
    char *accounts;
    char *partitions;
    char *qos;
    uint32_t *users;
    uint32_t *states;
    size_t user_count;
    size_t state_count;
    bool all_states;
};

static void json_string(const char *value)
{
    if (!value) {
        fputs("null", stdout);
        return;
    }
    putchar('"');
    for (const unsigned char *p = (const unsigned char *)value; *p; p++) {
        if (*p == '"' || *p == '\\') {
            putchar('\\');
            putchar(*p);
        } else if (*p < 32) {
            printf("\\u%04x", *p);
        } else {
            putchar(*p);
        }
    }
    putchar('"');
}

static void text(const char *key, const char *value)
{
    printf(",\"%s\":", key);
    json_string(value);
}

static void number(const char *key, uint64_t value, uint64_t unset, uint64_t infinite)
{
    printf(",\"%s\":", key);
    if (value == unset || value == infinite)
        fputs("null", stdout);
    else
        printf("%" PRIu64, value);
}

static bool contains(const char *choices, const char *value, bool fold)
{
    if (!choices)
        return true;
    if (!value)
        return false;
    for (const char *p = choices; *p;) {
        size_t length = strcspn(p, ",");
        if (strlen(value) == length && (fold ? !strncasecmp(p, value, length) : !strncmp(p, value, length)))
            return true;
        p += length;
        if (*p)
            p++;
    }
    return false;
}

static bool partition_matches(const char *choices, const char *partition)
{
    if (!choices)
        return true;
    char *copy = strdup(partition ? partition : ""), *save = NULL;
    bool found = false;
    if (!copy) {
        fputs("native queue allocation failed\n", stderr);
        exit(1);
    }
    for (char *part = strtok_r(copy, ",", &save); part; part = strtok_r(NULL, ",", &save)) {
        if (contains(choices, part, false)) {
            found = true;
            break;
        }
    }
    free(copy);
    return found;
}

static bool selected(const job_info_t *job, const struct selections *filter)
{
    if (!job->step_id.job_id || !contains(filter->accounts, job->account, true)
        || !contains(filter->qos, job->qos, true) || !partition_matches(filter->partitions, job->partition))
        return false;
    if (filter->user_count) {
        size_t i = 0;
        while (i < filter->user_count && filter->users[i] != job->user_id)
            i++;
        if (i == filter->user_count)
            return false;
    }
    if (filter->all_states)
        return true;
    if (filter->state_count) {
        for (size_t i = 0; i < filter->state_count; i++) {
            uint32_t state = filter->states[i];
            bool match = (state & JOB_STATE_FLAGS) ? (state & job->job_state) : (state == job->job_state);
            if (match)
                return true;
        }
        return false;
    }
    uint32_t base = job->job_state & JOB_STATE_BASE;
    return base == JOB_PENDING || base == JOB_RUNNING || base == JOB_SUSPENDED
        || (job->job_state & (JOB_COMPLETING | JOB_STAGE_OUT));
}

static bool parse_numbers(char *input, uint32_t **values, size_t *count, bool states)
{
    char *save = NULL;
    *values = calloc(strlen(input) + 1, sizeof(uint32_t));
    if (!*values)
        return false;
    for (char *value = strtok_r(input, ",", &save); value; value = strtok_r(NULL, ",", &save)) {
        uint32_t number;
        if (states) {
            number = slurm_job_state_num(value);
            if (number == NO_VAL)
                return false;
        } else {
            char *end = NULL;
            unsigned long parsed = strtoul(value, &end, 10);
            if (*value && !*end && parsed < NO_VAL) {
                number = parsed;
            } else {
                struct passwd *entry = getpwnam(value);
                if (!entry)
                    return false;
                number = entry->pw_uid;
            }
        }
        (*values)[(*count)++] = number;
    }
    return *count > 0;
}

static void print_job(const job_info_t *job)
{
    const struct { uint32_t bit; const char *name; } flags[] = {
        {JOB_LAUNCH_FAILED,"LAUNCH_FAILED"}, {JOB_REQUEUE,"REQUEUED"},
        {JOB_REQUEUE_HOLD,"REQUEUE_HOLD"}, {JOB_SPECIAL_EXIT,"SPECIAL_EXIT"},
        {JOB_RESIZING,"RESIZING"}, {JOB_CONFIGURING,"CONFIGURING"},
        {JOB_COMPLETING,"COMPLETING"}, {JOB_STOPPED,"STOPPED"},
        {JOB_RECONFIG_FAIL,"RECONFIG_FAIL"}, {JOB_POWER_UP_NODE,"POWER_UP_NODE"},
        {JOB_REVOKED,"REVOKED"}, {JOB_REQUEUE_FED,"REQUEUE_FED"},
        {JOB_RESV_DEL_HOLD,"RESV_DEL_HOLD"}, {JOB_SIGNALING,"SIGNALING"},
        {JOB_STAGE_OUT,"STAGE_OUT"}, {JOB_EXPEDITING,"EXPEDITING"}
    };
    printf("{\"job_id\":%u,\"user_id\":%u,\"association_id\":%u,\"job_state\":[", job->step_id.job_id, job->user_id, job->assoc_id);
    json_string(slurm_job_state_string(job->job_state & JOB_STATE_BASE));
    for (size_t i = 0; i < sizeof(flags)/sizeof(*flags); i++) {
        if (job->job_state & flags[i].bit) {
            putchar(',');
            json_string(flags[i].name);
        }
    }
    putchar(']');
    text("name", job->name);
    text("account", job->account);
    text("partition", job->partition);
    text("qos", job->qos);
    text("nodes", job->nodes);
    text("tres_per_node", job->tres_per_node);
    text("memory_per_tres", job->mem_per_tres);
    text("array_task_string", job->array_task_str);
    text("state_reason", slurm_job_state_reason_string(job->state_reason));
    number("array_job_id", job->array_job_id, NO_VAL, INFINITE);
    number("array_task_id", job->array_task_id, NO_VAL, INFINITE);
    number("priority", job->priority, NO_VAL, INFINITE);
    number("cpus", job->num_cpus, NO_VAL, INFINITE);
    number("node_count", job->num_nodes, NO_VAL, INFINITE);
    number("tasks", job->num_tasks, NO_VAL, INFINITE);
    number("submit_time", job->submit_time, NO_VAL64, INFINITE64);
    number("start_time", job->start_time, NO_VAL64, INFINITE64);
    number("end_time", job->end_time, NO_VAL64, INFINITE64);
    number("suspend_time", job->suspend_time, NO_VAL64, INFINITE64);
    number("pre_sus_time", job->pre_sus_time, NO_VAL64, INFINITE64);
    uint64_t memory = job->pn_min_memory;
    number((memory & MEM_PER_CPU) ? "memory_per_cpu" : "memory_per_node",
        memory & ~MEM_PER_CPU, NO_VAL64 & ~MEM_PER_CPU, INFINITE64 & ~MEM_PER_CPU);
    putchar('}');
}

int main(int argc, char **argv)
{
    long api_version = slurm_api_version();
    if ((api_version >> 16) != EXPECTED_SLURM_API_MAJOR) {
        fputs("Slurm client library ABI does not match the build headers\n", stderr);
        return 1;
    }
    if (argc == 2 && !strcmp(argv[1], "--version")) {
        printf("{\"slurm_header_version\":%u,\"slurm_library_api\":%ld}\n",
               SLURM_VERSION_NUMBER, api_version);
        return 0;
    }
    struct selections filter = {0};
    static const struct option options[] = {
        {"json", no_argument, NULL, 'j'}, {"local", no_argument, NULL, 'l'},
        {"user", required_argument, NULL, 'u'}, {"account", required_argument, NULL, 'a'},
        {"partition", required_argument, NULL, 'p'}, {"qos", required_argument, NULL, 'q'},
        {"states", required_argument, NULL, 't'}, {NULL, 0, NULL, 0}
    };
    int option;
    while ((option = getopt_long(argc, argv, "", options, NULL)) != -1) {
        switch (option) {
            case 'j':
            case 'l':
                break;
            case 'a':
                filter.accounts = optarg;
                break;
            case 'p':
                filter.partitions = optarg;
                break;
            case 'q':
                filter.qos = optarg;
                break;
            case 'u':
                if (!parse_numbers(optarg, &filter.users, &filter.user_count, false))
                    return 1;
                break;
            case 't':
                filter.all_states = !strcasecmp(optarg, "all");
                if (!filter.all_states && !parse_numbers(optarg, &filter.states, &filter.state_count, true))
                    return 1;
                break;
            default:
                return 1;
        }
    }
    if (optind != argc)
        return 1;
    slurm_init(NULL);
    job_info_msg_t *jobs = NULL;
    int status = filter.user_count == 1 ? slurm_load_job_user(&jobs, filter.users[0], SHOW_LOCAL)
                                        : slurm_load_jobs(0, &jobs, SHOW_LOCAL);
    if (status != SLURM_SUCCESS) {
        fputs("native queue read failed\n", stderr);
        return 1;
    }
    slurm_conf_t *config = NULL;
    const char *cluster = jobs->record_count ? jobs->job_array[0].cluster : NULL;
    if (!cluster) {
        if (slurm_load_ctl_conf(0, &config) != SLURM_SUCCESS)
            return 1;
        cluster = config->cluster_name;
    }
    fputs("{\"meta\":{\"slurm\":{\"cluster\":", stdout);
    json_string(cluster);
    fputs("}},\"errors\":[],\"warnings\":[],\"jobs\":[", stdout);
    bool first = true;
    for (uint32_t i = 0; i < jobs->record_count; i++) {
        if (!selected(&jobs->job_array[i], &filter))
            continue;
        if (!first)
            putchar(',');
        first = false;
        print_job(&jobs->job_array[i]);
    }
    fputs("]}\n", stdout);
    if (config) {
#if SLURM_SERIES == (SLURM_VERSION_NUM(25, 11, 0) >> 8)
        slurm_free_ctl_conf(config);
#else
        slurm_free_conf(config);
#endif
    }
    slurm_free_job_info_msg(jobs);
    slurm_fini();
    free(filter.users);
    free(filter.states);
    return fflush(stdout) == EOF || ferror(stdout) ? 1 : 0;
}
