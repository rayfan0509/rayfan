"""Match JSON-RPC replies to the one-based IDs assigned to batch calls."""


def ordered_results(data, count):
    if not isinstance(data, list) or len(data) != count:
        return None
    by_id = {}
    for reply in data:
        if not isinstance(reply, dict):
            return None
        key = reply.get("id")
        if type(key) is not int or not 1 <= key <= count or key in by_id:
            return None
        by_id[key] = reply
    if not any("result" in reply for reply in data):
        return None
    return [by_id[key] for key in range(1, count + 1)]
