#include "resource_broker.h"

#include <float.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

rb_policy rb_default_policy(void) {
    return (rb_policy){.base_share = 1, .burst_share = 2, .ramp_seconds = 15, .backfill_seconds = 60};
}

rb_host_state rb_host_state_make(double capacity) {
    return (rb_host_state){.capacity = capacity, .idle_cores = -1, .available_memory = -1};
}

static bool goes_after(const rb_demand *a, const rb_demand *b) {
    if (a->priority != b->priority) return a->priority < b->priority;
    return a->sequence > b->sequence;
}

void rb_order(const rb_demand *queue, size_t count, size_t *order) {
    for (size_t index = 0; index < count; index++) order[index] = index;
    for (size_t pass = 1; pass < count; pass++) {
        size_t item = order[pass];
        size_t index = pass;
        while (index > 0 && goes_after(&queue[order[index - 1]], &queue[item])) {
            order[index] = order[index - 1];
            index--;
        }
        order[index] = item;
    }
}

bool rb_grant_is_ramping(const rb_policy *policy, const rb_grant *grant, double now) {
    if (now - grant->granted_at >= policy->ramp_seconds) return false;
    return !(grant->peak_cores >= grant->weight / 2);
}

double rb_grant_outstanding_memory(const rb_grant *grant) {
    if (grant->footprint < 0) return grant->memory;
    return fmax(0, grant->memory - grant->footprint);
}

static void gib(double bytes, char out[32]) {
    rb_tenths(bytes / 1073741824.0, out);
}

bool rb_budget_refusal(const rb_policy *policy, const rb_demand *demand, const rb_grant *grants, size_t grant_count,
                       const rb_host_state *host, double now, char *reason, size_t size) {
    double committed = 0;
    double outstanding = 0;
    double ramping = 0;
    size_t budgeted = 0;
    for (size_t index = 0; index < grant_count; index++) {
        const rb_grant *grant = &grants[index];
        if (grant->weight <= 0) continue;
        budgeted++;
        committed += grant->weight;
        outstanding += rb_grant_outstanding_memory(grant);
        if (rb_grant_is_ramping(policy, grant, now)) ramping += grant->weight;
    }
    if (budgeted == 0) return false;
    char a[32], b[32];
    if (host->pressure == RB_PRESSURE_CRITICAL) {
        snprintf(reason, size, "memory pressure is critical");
        return true;
    }
    if (host->thermal >= RB_THERMAL_TRAPPING) {
        snprintf(reason, size, "the host is thermally throttled");
        return true;
    }
    if (host->available_memory >= 0 && host->available_memory - outstanding < demand->memory) {
        gib(fmax(0, host->available_memory - outstanding), a);
        gib(demand->memory, b);
        snprintf(reason, size, "%s GiB of memory is free beyond what running commands still take, it needs %s", a, b);
        return true;
    }
    if (committed + demand->weight <= host->capacity * policy->base_share) return false;
    if (host->pressure == RB_PRESSURE_WARNING) {
        snprintf(reason, size, "memory pressure is elevated");
        return true;
    }
    if (host->swapping) {
        snprintf(reason, size, "the host is swapping");
        return true;
    }
    if (host->thermal == RB_THERMAL_HEAVY) {
        snprintf(reason, size, "the host is under heavy thermal pressure");
        return true;
    }
    double burst = host->capacity * policy->burst_share;
    if (committed + demand->weight > burst) {
        rb_tenths(committed, a);
        rb_tenths(burst, b);
        snprintf(reason, size, "%s of %s cores are committed", a, b);
        return true;
    }
    if (host->idle_cores < 0) {
        snprintf(reason, size, "waiting for the first CPU sample");
        return true;
    }
    double headroom = host->idle_cores - ramping;
    if (headroom < demand->weight) {
        rb_tenths(fmax(0, headroom), a);
        rb_tenths(demand->weight, b);
        snprintf(reason, size, "%s cores are idle, it needs %s", a, b);
        return true;
    }
    return false;
}

static bool same_key(const rb_grant *grant, const rb_demand *demand) {
    return strcmp(grant->key, demand->key) == 0;
}

void rb_admissions(const rb_policy *policy, const rb_demand *queue, size_t queue_count, const rb_grant *grants,
                   size_t grant_count, const rb_host_state *host, double now, rb_held_function held, void *context,
                   rb_outcome *outcomes) {
    rb_grant *working = malloc((grant_count + queue_count + 1) * sizeof(rb_grant));
    size_t *order = malloc((queue_count + 1) * sizeof(size_t));
    if (working == NULL || order == NULL) abort();
    if (grant_count > 0) memcpy(working, grants, grant_count * sizeof(rb_grant));
    size_t working_count = grant_count;
    rb_order(queue, queue_count, order);
    bool blocked = false;
    double blocked_weight = 0;
    int blocked_by = 0;
    for (size_t position = 0; position < queue_count; position++) {
        size_t index = order[position];
        const rb_demand *demand = &queue[index];
        rb_outcome *outcome = &outcomes[index];
        *outcome = (rb_outcome){.admitted = false, .slot = -1};
        int slot = -1;
        if (demand->kind == RB_EXCLUSIVE) {
            bool taken = false;
            for (size_t grant = 0; grant < working_count && !taken; grant++) taken = same_key(&working[grant], demand);
            if (taken) {
                outcome->wait.kind = RB_WAIT_NAME_HELD;
                continue;
            }
        } else if (demand->kind == RB_SLOTS) {
            for (int candidate = 0; candidate < demand->slots && slot < 0; candidate++) {
                bool taken = false;
                for (size_t grant = 0; grant < working_count && !taken; grant++) {
                    taken = same_key(&working[grant], demand) && working[grant].slot == candidate;
                }
                if (!taken && !(held && held(context, demand, candidate))) slot = candidate;
            }
            if (slot < 0) {
                outcome->wait.kind = RB_WAIT_SLOTS_FULL;
                continue;
            }
        }
        if (demand->weight > 0) {
            if (blocked && demand->weight >= blocked_weight) {
                outcome->wait.kind = RB_WAIT_BEHIND;
                outcome->wait.behind = blocked_by;
                continue;
            }
            if (rb_budget_refusal(policy, demand, working, working_count, host, now, outcome->wait.text,
                                  sizeof(outcome->wait.text))) {
                outcome->wait.kind = RB_WAIT_BUDGET;
                bool backfill = demand->priority == 0 && now - demand->queued_at < policy->backfill_seconds;
                double limit = backfill ? demand->weight : DBL_MIN;
                blocked_weight = blocked ? fmin(blocked_weight, limit) : limit;
                if (!blocked) blocked_by = demand->id;
                blocked = true;
                continue;
            }
        }
        if (slot < 0 && held && held(context, demand, -1)) {
            outcome->wait.kind = RB_WAIT_EXTERNALLY_HELD;
            continue;
        }
        outcome->admitted = true;
        outcome->slot = slot;
        working[working_count++] = (rb_grant){
            .id = demand->id, .key = demand->key, .kind = demand->kind, .weight = demand->weight,
            .memory = demand->memory, .slot = slot, .granted_at = now, .peak_cores = -1, .footprint = -1,
        };
    }
    free(order);
    free(working);
}

bool rb_weight_cores(const char *label, double capacity, double *cores) {
    if (label == NULL || *label == '\0' || strcmp(label, "light") == 0) {
        *cores = 0;
        return true;
    }
    if (strcmp(label, "heavy") == 0) {
        *cores = capacity * RB_HEAVY_SHARE;
        return true;
    }
    if (strcmp(label, "medium") == 0) {
        *cores = capacity * RB_MEDIUM_SHARE;
        return true;
    }
    double value = 0;
    if (!rb_parse_double(label, &value) || value < 0 || value > RB_MAXIMUM_CORES) return false;
    *cores = value;
    return true;
}

double rb_weight_memory(double weight, double capacity) {
    if (capacity <= 0) return 0;
    return RB_HEAVY_MEMORY * weight / (capacity * RB_HEAVY_SHARE);
}
