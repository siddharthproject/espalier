Feature: what the studio may show

  Scenario: secrets stay hidden
    Given a project
    And the project has a secret in "config/prod.env"
    When the studio opens "config/prod.env"
    Then the studio refuses
    And "Refuse with the reason" ran

  Scenario: code is shown
    Given a project
    When the studio opens "src/app.py"
    Then the studio shows it
