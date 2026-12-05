/* Synthetic records cross the real compiled projection and Python CLI. */
#define main native_reader_main
#define slurm_init fixture_init
#define slurm_fini fixture_fini
#define slurm_load_jobs fixture_load_jobs
#define slurm_load_job_user fixture_load_user
#define slurm_free_job_info_msg fixture_free_jobs
#define slurm_load_ctl_conf fixture_load_config
#define slurm_free_ctl_conf fixture_free_config
#define slurm_free_conf fixture_free_config
#include "../site/native-jobs/sai-slurm-jobs.c"
#undef main

void fixture_init(const char *config) { (void)config; }
void fixture_fini(void) {}
void fixture_free_jobs(job_info_msg_t *jobs) { (void)jobs; }
void fixture_free_config(slurm_conf_t *config) { (void)config; }

int fixture_load_config(time_t update, slurm_conf_t **config)
{
    (void)update;
    static slurm_conf_t value = {.cluster_name = "cluster-a"};
    *config = &value;
    return 0;
}

int fixture_load_jobs(time_t update, job_info_msg_t **jobs, uint16_t flags)
{
    (void)update;
    if (flags != SHOW_LOCAL || getenv("NATIVE_FIXTURE_FAILURE")) return -1;
    static job_info_t rows[4];
    static job_info_msg_t result;
    for (int i = 0; i < 4; i++) {
        rows[i] = (job_info_t){
            .step_id.job_id = 42 + i, .array_task_id = NO_VAL, .cluster = "cluster-a",
            .name = "sim|\"\\\n\x1f中文", .account = "research", .user_id = getuid(),
            .job_state = JOB_RUNNING, .priority = 100, .partition = "gpu-standard,other",
            .qos = "normal", .num_cpus = 16, .num_nodes = 2, .num_tasks = 8,
            .nodes = "compute-[a,b]", .submit_time = 1790000000, .start_time = 1790000020,
            .tres_per_node = "gres/gpu:type-a:2,gres/gpu:type-b:1",
            .pn_min_memory = MEM_PER_CPU | 2048,
            .command = "private executable", .work_dir = "/private/work"
        };
    }
    rows[1].job_state = JOB_PENDING;
    rows[1].array_job_id = 40;
    rows[1].array_task_id = 0;
    rows[1].state_reason = WAIT_RESOURCES;
    rows[1].start_time = 1890000000;
    rows[1].mem_per_tres = "gpu:15360";
    rows[2].job_state |= JOB_COMPLETING;
    rows[2].pn_min_memory = 8192;
    rows[3].user_id = 4294967290U;
    rows[3].job_state = JOB_PENDING;
    rows[3].array_job_id = 40;
    rows[3].array_task_str = "2-8:2%2";
    rows[3].pn_min_memory = NO_VAL64;
    rows[3].state_reason = WAIT_ASSOC_GRP_JOB;
    rows[3].state_desc = "Arrears: untrusted description";
    result.job_array = rows;
    result.record_count = getenv("NATIVE_FIXTURE_EMPTY") ? 0 : 4;
    *jobs = &result;
    return 0;
}

int fixture_load_user(job_info_msg_t **jobs, uint32_t user, uint16_t flags)
{
    if (user != getuid()) return -1;
    return fixture_load_jobs(0, jobs, flags);
}

int main(int argc, char **argv)
{
    return native_reader_main(argc, argv);
}
