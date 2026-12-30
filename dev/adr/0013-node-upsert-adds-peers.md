# 13. `node_upsert` Adds Peers Without Removing the Others

**Status:** Accepted
**Date:** 2026-12-25
**Author:** @bkohler

## Context

An agent that creates a device in a site, or adds a node to a group, has to set
relationships. `node_upsert` accepted attributes only, so the agent wrote a
GraphQL mutation and sent it with `mutate_graphql`
([issue 275](https://github.com/opsmill/infrahub-mcp/issues/275)).
`mutate_graphql` is annotated as destructive, so a client that asks the user
before each destructive call also asked when the agent only added a peer.

In an update mutation, Infrahub reads the value of a relationship of cardinality
many as the complete list of its peers, and removes the peers that are not in the
list. An agent that knows one new peer and sends only this one would remove all
the others.

## Decision

- `data` accepts relationships next to attributes. The schema of the kind tells
  them apart.
- A peer is a string: its ID, or its kind and human-friendly ID, such as
  `LocationSite__atl1`. `find_paths` and `find_reachable` accept the same format,
  and the kind makes it work for a relationship to a generic.
- On an update, the peer of a relationship of cardinality one is replaced. The
  peers of a relationship of cardinality many are added, with the
  `RelationshipAdd` mutation.
- `null` and an empty list are errors that name `mutate_graphql`. `node_upsert`
  never leaves a relationship without a peer, so it keeps the annotation
  `destructive_hint=False`.
- `children` in a hierarchy is refused: the agent sets `parent` on each child.
  `RelationshipAdd` does not check that the child has no other parent, and the
  update mutation of the child does.
- The server looks up every peer before it writes. It asks Infrahub for the kind
  that the relationship accepts, so it also finds an ID of the wrong kind.

## Consequences

- To remove a peer, or to replace a whole list, the agent uses `mutate_graphql`.
- An update that contains peers of cardinality many sends more than one mutation.
  When Infrahub refuses or does not confirm a later one, the earlier ones stay,
  and the error lists the fields that were saved. A second call with the same
  data has the same result as one successful call.
- Each relationship in `data` costs one more query to Infrahub, and each peer
  named by its human-friendly ID another one.

## Alternatives Considered

### The list replaces all the peers

This is what the update mutation of Infrahub does. Rejected because an incomplete
list removes peers, and the tool would need the destructive annotation.

### Operations inside the value, such as `{"add": [...], "remove": [...]}`

Rejected because the agent would have to learn a second format for the same tool,
and the removal would make the tool destructive.

### Add the new peers to the list read from Infrahub, and send the complete list

One mutation would be enough. Rejected because a peer that another user adds
between the read and the write would be removed.

## References

- [`src/infrahub_mcp/node_data.py`](../../src/infrahub_mcp/node_data.py)
- [Issue 275](https://github.com/opsmill/infrahub-mcp/issues/275)
