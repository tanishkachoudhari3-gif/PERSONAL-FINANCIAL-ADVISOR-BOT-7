#ifndef FINANCE_ENGINE_H
#define FINANCE_ENGINE_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

double finance_total(const double *values, size_t count);
double finance_balance(double income, double expenses);
double finance_savings(double income, double expenses);
double finance_savings_percentage(double income, double expenses);
double finance_budget_utilization(double expenses, double budget);
double finance_yearly_projection(double monthly_savings);
int finance_is_discretionary(const char *category);
int finance_review_unnecessary(const char *category, double amount);
int finance_recommendation_code(double income, double expenses, double budget);

#ifdef __cplusplus
}
#endif
#endif
