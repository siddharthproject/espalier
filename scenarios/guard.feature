Feature: the guard, while an agent works

  @box:allowed
  Scenario: a build may add to an inner layer
    Given a project
    And a build is running
    When the agent writes "design/orders/save.mmd"
    Then "Allowed?" takes "yes"
    And "Deny with the reason" did not run
    And it is allowed

  Scenario: the guard answers quickly
    Given a project
    And a build is running
    When the agent edits "src/app.py" 50 times
    Then "Allowed?" ran 50 times
    And "Allowed?" answers within 5 ms for 95% of runs

  Scenario: the Claude fence really blocks code during a plan
    Given a project
    When Claude Code is fenced for a plan and the agent writes "src/app.py"
    Then it is blocked
