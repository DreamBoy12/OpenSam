func supportsTRAEApproval(_ label: String, selectedProject: Bool) -> Bool {
    label == "手动审批" || (selectedProject && label == "完全访问")
}
