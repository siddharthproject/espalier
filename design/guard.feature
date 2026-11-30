Feature: guard

  @box:allowed
  Scenario: a plan cannot write code
    Given a project
    And a plan is running
    When the agent writes "src/app.py"
    Then "Allowed?" takes "no"
    And "Deny with the reason" ran
    And it is blocked
    And the agent is told "no code"

  @box:allowed
  Scenario: a build may run the test suite
    Given a project
    And a build is running
    When the agent runs "pytest -q"
    Then "Allowed?" takes "yes"
    And it is allowed
