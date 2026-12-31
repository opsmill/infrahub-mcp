---
name: answer-infra-question
description: "Answer questions about the infrastructure data in the connected Infrahub instance: look up, list, count or compare nodes, follow their relationships, and find what depends on a node. Use when the user asks which devices, interfaces, sites, racks, IP addresses, VLANs, circuits or services exist, how many there are, how they are configured or connected, what a failure would affect, or what changed on a branch, even if they do not mention Infrahub. Do not use to change data, to write schema, generator, transform, check, object or menu files in a repository, or to run infrahubctl."
---

# Answer a question about infrastructure data

Answer from the data that the tools return. Do not guess a kind, a filter key or a value. The kinds and values in this skill, such as `LocationSite` and `atl1`, are examples: use the ones of the connected instance.

## 1. Choose the branch

The tools read the default branch unless you pass `branch`, except `get_branch_diff` and `get_generators`, which use the session branch.

- If the user names a branch, pass `branch` to every call, `get_schema` included. The schema can differ between branches, and the `infrahub://schema` resource only describes the default branch.
- If the user asks about a change from this conversation that is not merged yet, pass the `session_branch` that `get_session_info()` returns.

## 2. Find the kind and its filters

1. Call `get_schema()` to list the kinds. Skip this call when the user names the kind.
2. Call `get_schema(kind="LocationSite")` to get the attributes, the relationships and the filter keys of the kind.

If the kind does not exist, the error lists the valid kinds. Choose one of them.

## 3. Read the nodes

- **List nodes:** `get_nodes(kind="LocationSite", filters={"name__value": "atl1"})`. It returns display labels. Add `include_attributes=true` to get the attribute values and the display labels of the peers.
- **Count nodes:** `get_nodes(kind="LocationSite", limit=1)`. Report `total_count`, not the length of the list. The value `-1` means that the count failed: report the total as unknown.
- **Find a node from a part of a value:** `search_nodes(query="atl", kind="LocationSite")`. It returns at most 10 display labels, or up to 100 with `limit`, and does not say whether more nodes match.
- **Find how two nodes are connected:** `find_paths(source="<node ID>", destination="<node ID>")`. It returns at most 10 paths: if there are 10, tell the user that there can be more.
- **Find what depends on a node, or what a failure affects:** `find_reachable(source="<node ID>", target_kinds=["InfraDevice"])`. It returns at most 20 nodes, or up to 200 with `max_results`.
- **List what changed on a branch:** `get_branch_diff(branch="<branch>")`. It leaves out changes to a branch-agnostic kind, attribute or relationship. While `next_offset` is not null, read the next page with `offset`. A `message` in the result means that the list is missing or not up to date: do what it says, or tell the user.
- **Anything else:** `query_graphql(query="...")`.

### Do not report a partial list as complete

`get_nodes` returns 50 nodes unless you pass `limit`. Unless `has_more` is false, read the next page with `offset`, or tell the user that the list is partial and give `total_count`. If `has_more` is null, the count failed: stop at the first page that has no nodes, and report the total as unknown, never as `-1`.

When a result of `search_nodes` or `find_reachable` reaches its maximum, call the tool again with a higher maximum, or tell the user that there can be more nodes.

`find_paths` and `find_reachable` only search paths of at most 5 relationships, unless you pass `max_depth` (maximum 30). If the result is empty, or the user asks for everything that a failure affects, call the tool again with a higher `max_depth`, or tell the user the depth that you searched.

`find_reachable` returns one entry per path, so a node can be in several entries. Report the number of different nodes, not `count`. If `count` is 500, which is the maximum, nodes can be missing: tell the user.

### Get a node ID

`find_paths` and `find_reachable` need the ID of a node, not its display label. Call `get_nodes(kind="InfraDevice", filters={"name__value": "atl1-edge1"}, include_attributes=true)` and take the ID from the `index` column.

### Write a GraphQL query

Pass each filter as an argument of the kind. There is no `filters:` argument. Write the values in the query, because `query_graphql` does not accept variables.

```graphql
query {
  LocationSite(name__value: "atl1") {
    count
    edges {
      node {
        id
        display_label
        devices { edges { node { id display_label } } }
      }
    }
  }
}
```

To read a node from its ID, query `LocationSite(ids: ["<node ID>"])`, because `get_nodes` cannot filter on a node ID.

## 4. Correct a call that fails

Do not send the same call again unless the error says to wait first. Change it with the valid kinds or filter keys that the error lists. If the branch does not exist, read `infrahub://branches` for the names of the branches.

If `find_paths` or `find_reachable` fails because it requires Infrahub 1.10 or later, use `query_graphql` to read the peers of the node, then the peers of those nodes.

If the error is not about the call, for example because the server cannot connect to Infrahub, report the error to the user.

## 5. Answer the user

Give the answer, then the kind, the filters and the branch that you used. If no node matches, say so, and say what you searched for.
