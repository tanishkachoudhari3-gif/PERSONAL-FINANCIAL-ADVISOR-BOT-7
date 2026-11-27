#include "finance_engine.h"
#include <math.h>
#include <string.h>

double finance_total(const double *values, size_t count) {
    if (values == NULL) return 0.0;
    double total = 0.0;
    for (size_t i = 0; i < count; ++i) {
        if (isfinite(values[i])) total += values[i];
    }
    return total;
}

double finance_balance(double income, double expenses) {
    return (isfinite(income) ? income : 0.0) - (isfinite(expenses) ? expenses : 0.0);
}

double finance_savings(double income, double expenses) {
    return finance_balance(income, expenses);
}

double finance_savings_percentage(double income, double expenses) {
    if (!isfinite(income) || income <= 0.0) return 0.0;
    return (finance_savings(income, expenses) / income) * 100.0;
}

double finance_budget_utilization(double expenses, double budget) {
    if (!isfinite(budget) || budget <= 0.0) return expenses > 0.0 ? 100.0 : 0.0;
    return (expenses / budget) * 100.0;
}

double finance_yearly_projection(double monthly_savings) {
    return isfinite(monthly_savings) ? monthly_savings * 12.0 : 0.0;
}

int finance_is_discretionary(const char *category) {
    if (category == NULL) return 0;
    return strcmp(category, "Shopping") == 0 ||
           strcmp(category, "Entertainment") == 0 ||
           strcmp(category, "Travel") == 0;
}

/* Conservative prompts only: amount/category cannot prove a purchase was unnecessary. */
int finance_review_unnecessary(const char *category, double amount) {
    if (category == NULL || !isfinite(amount) || amount <= 0.0) return 0;
    if (strcmp(category, "Shopping") == 0) return amount >= 50.0;
    if (strcmp(category, "Travel") == 0) return amount >= 100.0;
    if (strcmp(category, "Entertainment") == 0) return amount >= 25.0;
    return 0;
}

/* 0: healthy, 1: overspending, 2: low savings, 3: at/over budget. */
int finance_recommendation_code(double income, double expenses, double budget) {
    if (budget > 0.0 && finance_budget_utilization(expenses, budget) >= 100.0) return 3;
    if (income > 0.0 && expenses > income) return 1;
    if (income > 0.0 && finance_savings_percentage(income, expenses) < 20.0) return 2;
    return 0;
}
