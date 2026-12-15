# How to configure installable plugins

### Configure `jenkins_agent_labels` (deprecated)

> **Deprecated:** `jenkins_agent_labels` is used only as an initial value when the Jenkins node is
> first registered. Changing the configuration after registration does not update the existing
> Jenkins node; manual Jenkins node changes are preserved.

Use the `jenkins_agent_labels` configuration to assign initial labels to the agent's node on the
Jenkins server. The configuration is a space-separated list of node labels, as Jenkins labels are
delimited by spaces. If empty, the agent's node has the underlying machine's architecture as a
label by default, for instance `x86_64`.

The label is applied during the node's creation once an integration with the Jenkins server has
been established. To change labels on an existing node, update the node in Jenkins (for example
through the Jenkins UI, REST API, or JCasC), or remove and re-add the agent relation to recreate
the node. Removing the relation deletes the relation-managed Jenkins node.

```
juju config jenkins-agent jenkins_agent_labels='label1 label2 label3'
```
