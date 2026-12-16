package app.taskhub

import org.json.JSONObject
import taskhub.schema.TaskhubSchema as S

/**
 * Outbox rules: what to send next and what to do with the answers. Pure Kotlin.
 * Port of cli/outbox_logic.py; both pass schema/vectors/outbox.json.
 *
 * An op is {op_id, kind: "create"|"set", task, field?, ...}.
 * An answer is {op_id, status, result}: status is "ok", "conflict" or "rejected:<reason>".
 * A parked entry is an op the user must resolve (Keep Hub, Keep mine, Retry, Discard).
 *
 * - A parked conflict blocks only later ops on the same task and the same field. They stay queued, in order.
 * - A rejected create blocks its task: later ops on that task are never sent. They become dropped dependents.
 * - Any other rejection is parked for the user but blocks nothing.
 * - An op without an answer (network error, 5xx) stays queued, in its place.
 */
object OutboxLogic {
    const val MAX_OPS: Int = S.OPS_PER_REQUEST

    class Parked(val op: JSONObject, val status: String, val answer: JSONObject)

    data class Applied(val queue: List<JSONObject>, val parked: List<Parked>, val dropped: List<JSONObject>)

    private fun kind(op: JSONObject) = op.optString("kind")
    private fun task(op: JSONObject) = op.optString("task")
    private fun field(op: JSONObject): String? = if (op.isNull("field")) null else op.getString("field")

    private fun failedCreateTasks(parked: List<Parked>): Set<String> =
        parked.filter { kind(it.op) == "create" && it.status.startsWith("rejected:") }.map { task(it.op) }.toSet()

    private fun conflictKeys(parked: List<Parked>): Set<Pair<String, String?>> =
        parked.filter { it.status == "conflict" && kind(it.op) == "set" }.map { task(it.op) to field(it.op) }.toSet()

    /** Ops to send now: queue order, at most [max], skipping blocked ops. The inputs are not changed. */
    fun nextBatch(queue: List<JSONObject>, parked: List<Parked>, max: Int = MAX_OPS): List<JSONObject> {
        val failed = failedCreateTasks(parked)
        val held = conflictKeys(parked)
        val batch = ArrayList<JSONObject>()
        for (op in queue) {
            if (batch.size >= max) break
            if (kind(op) == "set" && task(op) in failed) continue
            if (kind(op) == "set" && (task(op) to field(op)) in held) continue
            batch.add(op)
        }
        return batch
    }

    /** The outbox after the hub answered [sent]. Throws IllegalArgumentException on an unknown answer status. The inputs are not changed. */
    fun applyAnswers(queue: List<JSONObject>, parked: List<Parked>, sent: List<JSONObject>, answers: Map<String, JSONObject>): Applied {
        val sentIds = sent.map { it.getString("op_id") }.toSet()
        val newQueue = ArrayList<JSONObject>()
        val newParked = ArrayList(parked)
        val dropped = ArrayList<JSONObject>()
        for (op in queue) {
            val id = op.getString("op_id")
            val answer = if (id in sentIds) answers[id] else null
            if (answer == null) { newQueue.add(op); continue }
            val status = answer.getString("status")
            when {
                status == "ok" -> {}
                status == "rejected:parent_failed" -> dropped.add(op)
                status == "conflict" || status.startsWith("rejected:") -> newParked.add(Parked(op, status, answer))
                else -> throw IllegalArgumentException("unknown answer status")
            }
        }
        val failed = failedCreateTasks(newParked)
        val kept = ArrayList<JSONObject>()
        for (op in newQueue) {
            if (kind(op) == "set" && task(op) in failed) dropped.add(op) else kept.add(op)
        }
        return Applied(kept, newParked, dropped)
    }
}
