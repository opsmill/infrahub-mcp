---
name: make-infra-change
description: "Create, update or delete nodes in the connected Infrahub instance on a session branch, verify the result, and open a proposed change for a person to review. Use when the user asks to add, rename, assign, correct or decommission a device, interface, site, rack, IP address, VLAN, circuit, service or other infrastructure data, or to run a generator, even if they do not mention Infrahub. Do not use to answer a question without changing data, to write schema, generator, transform, check, object or menu files in a repository, to run infrahubctl, or to merge a proposed change."
---

# Make a change to infrastructure data

The write tools write to the session branch. A person reviews the proposed change and merges it. The kinds and values in this skill, such as `InfraDevice` and `atl1-edge1`, are examples.

A change to a branch-agnostic kind, attribute or relationship takes effect on every branch at once, without a merge. The tools do not show which ones these are, so do not tell the user that nothing changes before the merge.

## 1. Check the session branch

Call `get_session_info()` each time the user asks for a change.

- If `session_branch` is null, the first write creates a session branch.
- If you did not write to `session_branch` in this conversation, it can contain other changes. Ask the user whether to continue on it, or to start a new one with `reset_session_branch()`.
- If you already opened a proposed change from `session_branch`, ask the same question.
- If the user names a branch, continue on that branch.

To continue on a branch, even one that you wrote to in this conversation, call `reset_session_branch(branch="<branch>")` before you read a node on it. A person can have merged or deleted the branch. `get_session_info` does not show this, and reads on a merged branch return old data.

- If the call fails because the branch is read-only, the branch is merged or being deleted. Ask the user whether to start a new one with `reset_session_branch()`.
- If the call fails for another reason, stop and report the error. Do not write to another branch.
- If `created` is true, the branch did not exist, and the call created it. Tell the user that it does not contain earlier changes.

When you continue on a new branch, do not use what you read before. Find the nodes again as in step 3 before you ask for a confirmation or write.

When a session branch exists, pass it as `branch` to `get_schema`, `get_nodes`, `search_nodes` and `query_graphql`. Without `branch`, they read the default branch.

## 2. Read the schema

Call `get_schema(kind="InfraDevice", branch="<session branch>")` to get the names of the attributes and relationships. The ones with `optional` set to false are mandatory. To find the kind, call `get_schema()` first. Do not guess a name.

## 3. Find the node

Call `get_nodes(kind="InfraDevice", filters={"name__value": "atl1-edge1"}, branch="<session branch>", include_attributes=true)`. The `index` column holds the node ID.

- If several nodes match, ask the user which one to change.
- If no node matches, look for another spelling with `search_nodes(query="edge1", kind="InfraDevice", branch="<session branch>")`.
- If the user asks for a new node and it already exists, do not create a second one. Ask the user whether to update it.

## 4. Ask before every deletion

Before you delete, give the user the kind, the display label and the ID of each node. Say that Infrahub can also delete peers of these nodes, such as the interfaces of a device, and that `get_schema` does not show which ones. Then wait for the user's confirmation. Do this for a deletion through `mutate_graphql` too. Also ask before you run a generator, because it deletes the nodes that it created earlier and no longer creates.

## 5. Write the change

- **Create a node:** `node_upsert(kind="InfraDevice", data={"name": "atl1-edge1", "site": "LocationSite__atl1"})`.
- **Update a node:** `node_upsert(kind="InfraDevice", id="<node ID>", data={"description": "Edge router", "vlans": ["<VLAN ID>"]})`.
- **Delete a node:** `node_delete(kind="InfraDevice", id="<node ID>")`.
- **Remove a peer, or make another change:** `mutate_graphql(query="...")`. Write the values in the mutation: it does not accept variables.
- **Run a generator, only if the user asks for it:** find it and its targets with `get_generators`. Call `run_generator(generator="<name>", target_node_ids=["<node ID>"])` once, then `wait_for_task(task_id="<task ID>")` until `finished` is true. Report the `state`.

Name a peer by its ID, or by its kind and human-friendly ID, such as `LocationSite__atl1`. On an update, `node_upsert` replaces the peer if the `cardinality` of the relationship is "one". If it is "many", it adds the peers and keeps the others. In a hierarchy, set the "parent" of the child: `node_upsert` refuses "children".

To remove a peer, use `RelationshipRemove`. Do not use `InfraDeviceUpdate` or `InfraDeviceUpsert` for a relationship with cardinality "many": they remove every peer that you do not list.

```graphql
mutation {
  RelationshipRemove(data: {id: "<device ID>", name: "vlans", nodes: [{id: "<VLAN ID>"}]}) {
    ok
  }
}
```

After each write:

- If the result of `node_upsert` contains `skipped_attributes`, those values were not saved: the names are wrong, or the attributes are read-only. To correct a name, call `node_upsert` again with the `id` from the result. Without the `id`, you create a second node.
- If the call fails, correct it with the information in the error. If Infrahub refused a part of an update, the error lists the fields that are already saved. Do not send the same call again unless the error says to retry.

## 6. Verify the change

Call `get_branch_diff()` to list the nodes that were added, updated or removed on the session branch, with their changed values and peers. While `next_offset` is not null, read the next page with `offset`. If the result contains a `message`, the list is missing or not up to date: do what it says, or call the tool again.

Compare the list with the request. Tell the user about each removed node or peer that they did not ask to remove. Do not undo a change that you did not make: other people can write to the branch.

The list leaves out changes to a branch-agnostic kind, attribute or relationship, and shortens long values and long lists of peers. To check these, read the node as in step 3.

## 7. Open the proposed change and report its checks

1. Call `propose_changes(title="...", description="...")` once, after you verify all the changes. It fails if the branch already has an open proposed change. That one includes your new writes: find its ID with `get_nodes(kind="CoreProposedChange", filters={"source_branch__value": "<session branch>", "state__value": "open"}, include_attributes=true)`, then start its checks again as described below.
2. Call `wait_for_proposed_change_checks(proposed_change_id="<ID>")`. If `finished` is false, this is not a success: the result is not known yet. Do what the `message` says.
3. Call `get_branch_diff()` again, because the checks can change nodes on the branch.
4. Give the user the ID of the proposed change, its source branch, the changes, and the `result` of the checks with the reason of each failure. Do not merge it, even if the checks passed.

If you write to the branch after the proposed change is open, Infrahub does not run the checks again, so their last result does not cover the new writes. Start them again:

1. If you do not have the `run_id` of the last result, call `wait_for_proposed_change_checks(proposed_change_id="<ID>")` first. While `finished` is false, `run_id` is null: do what the `message` says. If it tells you to start the checks again, continue without a `run_id`.
2. Start the checks as the description of `wait_for_proposed_change_checks` says.
3. Continue with step 2 of the list above, and pass the `run_id` as `previous_run_id`. Without it, you can get the old result.
